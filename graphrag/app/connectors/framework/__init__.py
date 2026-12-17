"""Shared framework for data source connectors.

A connector is a definition (metadata: connection fields, record types,
edges, checkpoint, filters, prompt guidance) plus an adapter that does only
what differs per source: its REST calls, paging and parsing. Everything else
(stored sources, HTTP retries, filters, schema, the sync loop) lives here.
"""
