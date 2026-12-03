"""Read what a connector stored on the graph without reading the stored text.

A connector checks a record's stored content hash, or only whether the record
exists, before it writes. Reading the whole record for that is not safe:
TigerGraph's REST service answers HTTP 400 for a record whose text holds a
TigerGraph log line with ``|errorcode:...|errormessage:...``, although the
reply carries the record, and pyTigerGraph's ``getVerticesById`` ignores its
``select`` argument. These reads ask TigerGraph for the one attribute needed,
or for none.
"""

from __future__ import annotations

from typing import Iterable
from urllib.parse import quote

import requests

# TigerGraph's code for an id that is not a vertex of the type.
_MISSING_VERTEX = "601"


def stored_values(conn, vertex_type: str, vertex_ids: Iterable[str],
                  attribute: str = "") -> dict[str, object]:
    """``{vertex_id: value}`` of ``attribute`` for the ids stored on the graph.

    Ids that are not on the graph are left out. With ``attribute`` empty no
    attribute is read and each stored id maps to ``None``, for an existence
    check.
    """
    found: dict[str, object] = {}
    base = f"{conn.restppUrl}/graph/{conn.graphname}/vertices/{quote(vertex_type, safe='')}/"
    for vertex_id in dict.fromkeys(str(v) for v in vertex_ids if v):
        url = f"{base}{quote(vertex_id, safe='')}?select={quote(attribute, safe='')}"
        try:
            reply = conn._req("GET", url, skipCheck=True, resKey="")
        except requests.HTTPError as exc:
            # The HTTP 400 described above still carries the record.
            reply = _reply_body(exc.response)
            if reply is None:
                raise
        if not isinstance(reply, dict):
            continue
        if reply.get("error"):
            if str(reply.get("code")) == _MISSING_VERTEX:
                continue
            raise RuntimeError(
                f"Reading {vertex_type} {vertex_id} failed: {reply.get('message', '')}"
            )
        for row in reply.get("results") or []:
            value = (row.get("attributes") or {}).get(attribute) if attribute else None
            if isinstance(value, dict):
                value = value.get("value")
            found[str(row.get("v_id") or vertex_id)] = value
    return found


def _reply_body(response) -> dict | None:
    """The JSON reply of a failed request when it is a TigerGraph reply that
    reports no error, else None."""
    try:
        body = response.json()
    except Exception:
        return None
    if isinstance(body, dict) and body.get("error") is False and "results" in body:
        return body
    return None


def stored_vertex_exists(conn, vertex_type: str, vertex_id: str) -> bool:
    """Whether ``vertex_id`` is a stored vertex of ``vertex_type``."""
    return vertex_id in stored_values(conn, vertex_type, [vertex_id])
