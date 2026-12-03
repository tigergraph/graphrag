"""Vertex types that the data-source connectors write on a graph.

A connector stores its records (issues, tickets, pages, their comments and
changes, and the people, organizations and attachments they name) with their
own ids and fields. Entity extraction must not create vertices of these types
from document text: it would add records without the connector's id, such as
a ConfluencePage named "$n", that count as real ones. On a graph with a
connector, entities found in text go to Entity instead.

The ECC service has ``common`` but not the connector code, so the types are
listed here. Keep each list in step with the connector's ``schema.py``.
"""

from __future__ import annotations

import json
import os
from typing import Set

# Key of each connector's sources in a graph's data_sources.json, and the
# vertex types that connector writes.
CONNECTOR_VERTEX_TYPES = {
    "sources": ("JiraIssue", "JiraComment", "JiraChange", "Person", "Attachment"),
    "zendesk_sources": (
        "ZendeskTicket", "ZendeskComment", "ZendeskChange",
        "Person", "Organization", "Attachment",
    ),
    "confluence_sources": (
        "ConfluencePage", "ConfluenceComment", "Person", "Organization", "Attachment",
    ),
}

CONFIG_ROOT = os.path.join("configs", "graph_configs")


def connector_vertex_types(graphname: str, config_root: str = CONFIG_ROOT) -> Set[str]:
    """The vertex types written by the connectors configured on ``graphname``,
    or an empty set when the graph has none."""
    if not graphname:
        return set()
    path = os.path.join(config_root, graphname, "data_sources.json")
    try:
        with open(path) as f:
            config = json.load(f)
    except (OSError, ValueError):
        return set()
    types: Set[str] = set()
    for key, vertex_types in CONNECTOR_VERTEX_TYPES.items():
        if (config or {}).get(key):
            types.update(vertex_types)
    return types
