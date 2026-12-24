"""Vertex types that the data-source connectors write on a graph.

A connector stores its records (issues, tickets, pages, their comments and
changes, and the people, organizations and attachments they name) with their
own ids and fields. Entity extraction must not create vertices of these types
from document text: it would add records without the connector's id, such as
a ConfluencePage named "$n", that count as real ones. On a graph with a
connector, entities found in text go to Entity instead.

The ECC service has ``common`` but not the connector definitions, so each
connector's store records the types it writes in the graph's
data_sources.json (``connector_vertex_types``, by source key) when its
sources are saved; this module reads them from there.
"""

from __future__ import annotations

import json
import os
from typing import Set

VERTEX_TYPES_KEY = "connector_vertex_types"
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
    if not isinstance(config, dict):
        return set()
    recorded = config.get(VERTEX_TYPES_KEY)
    types: Set[str] = set()
    for key, vertex_types in (recorded if isinstance(recorded, dict) else {}).items():
        if config.get(key) and isinstance(vertex_types, list):
            types.update(str(name) for name in vertex_types)
    return types
