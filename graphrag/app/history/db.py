"""Private TigerGraph transport and typed, bounded history readback."""

from __future__ import annotations

import json
import re
import ssl
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol
from urllib.parse import urlsplit

import httpx

KINDS = {
    "CH_User": "users", "CH_Conversation": "conversations", "CH_Message": "messages",
    "CH_Trace": "traces", "CH_TraceStep": "steps", "CH_Operation": "operations",
}
KEY_FIELD = {
    "CH_User": "principal_key", "CH_Conversation": "conversation_id",
    "CH_Message": "message_id", "CH_Trace": "trace_id",
    "CH_TraceStep": "step_id", "CH_Operation": "operation_id",
}
RELATIONS = {
    "CH_OWNS": ("CH_User", "CH_Conversation", "CH_OWNED_BY"),
    "CH_HAS_MESSAGE": ("CH_Conversation", "CH_Message", "CH_IN_CONVERSATION"),
    "CH_REPLIES_TO": ("CH_Message", "CH_Message", "CH_HAS_REPLY"),
    "CH_PREVIOUS": ("CH_Message", "CH_Message", "CH_NEXT"),
    "CH_HAS_TRACE": ("CH_Conversation", "CH_Trace", "CH_TRACE_OF"),
    "CH_FOR_QUESTION": ("CH_Trace", "CH_Message", "CH_QUESTION_TRACE"),
    "CH_FOR_MESSAGE": ("CH_Trace", "CH_Message", "CH_ANSWER_TRACE"),
    "CH_HAS_STEP": ("CH_Trace", "CH_TraceStep", "CH_STEP_OF"),
}
DEGREES = {
    "CH_Conversation": "owner_degrees", "CH_Message": "message_degrees", "CH_Trace": "trace_degrees",
}
QUERIES = frozenset({
    "ch_write_snapshot", "ch_pending_operations", "ch_list_conversations",
    "ch_get_messages", "ch_get_context", "ch_get_trace", "ch_retention",
})


class StorageError(RuntimeError):
    """The request failed or its outcome is unknown."""


class Transport(Protocol):
    def request(self, method: str, path: str, payload: dict | None,
                headers: dict[str, str]) -> tuple[int, dict]: ...


def private_client(origin: str, *, ca_file=None) -> httpx.Client:
    address = urlsplit(origin)
    if (address.scheme != "https" or not address.hostname or address.username is not None
            or address.password is not None or address.path not in {"", "/"} or address.query or address.fragment):
        raise ValueError("Use a trusted HTTPS server origin with no credentials, path or query")
    verify = ssl.create_default_context(cafile=ca_file) if ca_file else True
    return httpx.Client(
        base_url=origin, verify=verify, trust_env=False, follow_redirects=False,
        timeout=httpx.Timeout(connect=3, read=12, write=6, pool=3),
        limits=httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=30),
    )


def token_file(path: str) -> str:
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(8194)
        if len(raw) > 8193:
            raise StorageError("History bearer credential exceeds its limit")
        value = raw.decode("ascii").strip()
    except (OSError, UnicodeError):
        raise StorageError("History bearer credential is unavailable") from None
    if not re.fullmatch(r"[A-Za-z0-9._~-]{1,8192}", value):
        raise StorageError("History bearer credential is invalid")
    return value


class HttpTransport:
    def __init__(self, base_url: str, bearer: Callable[[], str], *, ca_file=None,
                 response_bytes: int = 32 * 1024 * 1024):
        self.client = private_client(base_url, ca_file=ca_file)
        self.bearer = bearer
        self.response_bytes = response_bytes

    def request(self, method, path, payload, headers):
        if not path.startswith("/restpp/") or path.startswith("//"):
            raise StorageError("History transport refused an unexpected request path")
        try:
            with self.client.stream(method, path, json=payload, headers={
                **headers, "Authorization": "Bearer " + self.bearer(),
            }) as reply:
                status = reply.status_code
                if status != 200:
                    return status, {}
                raw = bytearray()
                for part in reply.iter_bytes():
                    if len(raw) + len(part) > self.response_bytes:
                        raise StorageError("TigerGraph response exceeded the configured byte limit")
                    raw.extend(part)
        except httpx.RequestError as exc:
            raise StorageError(f"TigerGraph transport failed ({type(exc).__name__})") from None
        try:
            body = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise StorageError("TigerGraph returned an invalid JSON envelope") from None
        return status, body

    def close(self):
        self.client.close()


@dataclass(frozen=True)
class Snapshot:
    rows: dict[str, dict[str, dict]]
    links: frozenset[str]
    degrees: dict[str, dict[str, int]]

    def row(self, kind, ident):
        return self.rows[kind].get(ident)

    def connected(self, edge, source, target):
        return f"{edge}|{source}|{target}" in self.links

    def member(self, kind, ident, container, reverse):
        return self.degrees[kind].get(ident) == 1 and self.connected(reverse, ident, container)


class GraphDB:
    def __init__(self, transport: Transport, graph: str = "ChatHistory"):
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", graph):
            raise ValueError("Invalid history graph name")
        self.transport = transport
        self.graph = graph

    def _request(self, path, payload, headers=None):
        status, body = self.transport.request("POST", path, payload, headers or {})
        if status != 200 or not isinstance(body, dict) or body.get("error") is not False:
            code = body.get("code", "") if isinstance(body, dict) else ""
            safe_code = code if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", code) else "-"
            raise StorageError(f"TigerGraph request failed (HTTP {status}, code {safe_code})")
        return body

    def query(self, name, params):
        if name not in QUERIES:
            raise ValueError("History query is outside the allowlist")
        rows = self._request(f"/restpp/query/{self.graph}/{name}", params)["results"]
        if len(rows) != 1:
            raise StorageError("Unexpected number of query result records")
        return rows[0]

    def snapshot(self, ids, *, links=False):
        params = {key: sorted(set(ids.get(kind, ()))) for kind, key in KINDS.items()}
        if sum(map(len, params.values())) > 160:
            raise ValueError("History readback exceeds the maximum set size")
        row = self.query("ch_write_snapshot", {**params, "include_edges": links, "read_committed": True})
        if row.get("status") != "ok":
            raise StorageError("History readback rejected its input")
        return Snapshot(
            {kind: {v["v_id"]: v["attributes"] for v in row[key]} for kind, key in KINDS.items()},
            frozenset(row["links"]),
            {kind: {v["v_id"]: int(next(iter(v["attributes"].values()))) for v in row[key]}
             for kind, key in DEGREES.items()},
        )

    def pending(self):
        return [v["v_id"] for v in self.query("ch_pending_operations", {"read_committed": True})["pending"]]

    def vertices(self, rows, *, create=False, atomic=False):
        payload = {}
        for kind, records in rows.items():
            if not records:
                continue
            payload[kind] = {}
            for ident, attrs in records.items():
                primary = KEY_FIELD[kind]
                if primary in attrs and attrs[primary] != ident:
                    raise ValueError("Vertex ID and attribute disagree")
                payload[kind][ident] = {key: {"value": val} for key, val in attrs.items() if key != primary}
        if payload:
            setting = "new_vertex_only=true" if create else "update_vertex_only=true"
            headers = {"gsql-atomic-level": "atomic"} if atomic else {}
            self._request(f"/restpp/graph/{self.graph}?ack=all&{setting}", {"vertices": payload}, headers)

    def edges(self, links):
        payload = {}
        for edge, source, target in links:
            origin, destination, _ = RELATIONS[edge]
            payload.setdefault(origin, {}).setdefault(source, {}).setdefault(
                edge, {}).setdefault(destination, {})[target] = {}
        if payload:
            self._request(f"/restpp/graph/{self.graph}?ack=all&vertex_must_exist=true", {"edges": payload})
