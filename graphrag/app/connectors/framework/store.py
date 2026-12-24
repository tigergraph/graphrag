"""Stored data sources of one connector type, in the graph's data_sources.json.

Every connector keeps its sources under its own key of the one file per
graph (``configs/graph_configs/<graph>/data_sources.json``). What differs
between connectors (which connection fields are locked, which filter changes
reset the checkpoint, whether secrets are saved) comes from the definition.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from common.config import validate_graphname
from connectors.source_file import ensure_unique_source_id, load_document, replace_key

from .definition import ConnectorDefinition
from .filters import normalize_scope
from .source import DataSource, SyncState

MASKED_SECRET = "********"


class SourceStore:
    def __init__(
        self,
        definition: ConnectorDefinition,
        config_root: str = "configs/graph_configs",
        *,
        upgrade: Callable[[dict], dict] | None = None,
    ):
        self.definition = definition
        self.config_root = Path(config_root)
        # Turns an entry saved by an older version into the current form.
        self._upgrade = upgrade

    @property
    def file_key(self) -> str:
        return self.definition.file_key

    def path(self, graphname: str) -> Path:
        validate_graphname(graphname)
        return self.config_root / graphname / "data_sources.json"

    def load(self, graphname: str) -> list[DataSource]:
        path = self.path(graphname)
        if not path.exists():
            return []
        entries = load_document(path).get(self.file_key) or []
        if self._upgrade is not None:
            entries = [self._upgrade(dict(entry)) for entry in entries]
        # A field removed from the definition is dropped from sources saved
        # before, so they still load and save.
        declared = {field.name for field in self.definition.connection}
        entries = [
            {**entry, "connection": {k: v for k, v in (entry.get("connection") or {}).items() if k in declared}}
            if isinstance(entry, dict) else entry
            for entry in entries
        ]
        sources = [DataSource.model_validate(entry) for entry in entries]
        ids = [source.id for source in sources]
        if len(ids) != len(set(ids)):
            raise ValueError("data-source ids must be unique")
        return sources

    def save(self, graphname: str, sources: list[DataSource]) -> None:
        payload = []
        for source in sorted(sources, key=lambda item: item.id):
            entry = source.model_dump(mode="json")
            for name in self.definition.secret_fields():
                if not self.definition.store_secrets or not entry["connection"].get(name):
                    entry["connection"].pop(name, None)
            if entry.get("definition") is None:
                entry.pop("definition", None)
            payload.append(entry)
        replace_key(self.path(graphname), self.file_key, payload, self.definition.vertex_types())

    def list(self, graphname: str, *, redact: bool = True) -> list[dict]:
        return [
            self.redact(source) if redact else source.model_dump(mode="json")
            for source in self.load(graphname)
        ]

    def get(self, graphname: str, source_id: str) -> DataSource:
        for source in self.load(graphname):
            if source.id == source_id:
                return source
        raise KeyError(source_id)

    def upsert(self, graphname: str, submitted: DataSource) -> DataSource:
        """Save a source from the UI.

        The stored sync state is kept (only overlap_seconds comes from the
        form). A locked connection field cannot change once the source has
        been used. A changed connection needs a new test, and a changed
        filter in ``scope_resets_checkpoint`` starts the sync over.
        """
        if submitted.type != self.definition.type:
            raise ValueError(f"source type must be {self.definition.type}")
        path = self.path(graphname)
        ensure_unique_source_id(load_document(path) if path.exists() else {}, submitted.id, self.file_key)
        submitted.connection = self._clean_connection(submitted.connection)
        submitted.scope = normalize_scope(self.definition, submitted.scope)
        sources = self.load(graphname)
        existing = next((source for source in sources if source.id == submitted.id), None)
        overlap_given = "overlap_seconds" in submitted.sync.model_fields_set
        overlap = submitted.sync.overlap_seconds
        for name in self.definition.secret_fields():
            value = str(submitted.connection.get(name) or "")
            if (not value or value == MASKED_SECRET) and existing is not None:
                submitted.connection[name] = existing.connection.get(name, "")
            elif value == MASKED_SECRET:
                submitted.connection[name] = ""
        if existing is None:
            if not overlap_given:
                overlap = self.definition.checkpoint.overlap_seconds
            submitted.sync = SyncState(overlap_seconds=overlap)
        else:
            for name in self.definition.locked_fields():
                if submitted.connection.get(name) != existing.connection.get(name) and not existing.sync.unused():
                    raise ValueError(
                        f"{name} cannot be changed after a source has been used; "
                        "create a new source so the data already ingested stays separate"
                    )
            connection_changed = any(
                submitted.connection.get(field.name) != existing.connection.get(field.name)
                for field in self.definition.connection
                if not field.secret
            )
            submitted.sync = existing.sync.model_copy(deep=True)
            if overlap_given:
                submitted.sync.overlap_seconds = overlap
            if connection_changed:
                submitted.sync.last_tested_at = None
            if self._scope_resets(existing.scope, submitted.scope):
                submitted.sync.reset_position()
        sources = [source for source in sources if source.id != submitted.id] + [submitted]
        self.save(graphname, sources)
        return submitted

    def delete(self, graphname: str, source_id: str) -> None:
        sources = self.load(graphname)
        remaining = [source for source in sources if source.id != source_id]
        if len(remaining) == len(sources):
            raise KeyError(source_id)
        self.save(graphname, remaining)

    def update_runtime_state(self, graphname: str, source: DataSource) -> None:
        """Save only the sync state of a stored source."""
        sources = self.load(graphname)
        for stored in sources:
            if stored.id == source.id:
                stored.sync = source.sync
                self.save(graphname, sources)
                return
        raise KeyError(source.id)

    def redact(self, source: DataSource) -> dict:
        payload = source.model_dump(mode="json")
        for name in self.definition.secret_fields():
            payload["connection"][name] = ""
        if payload.get("definition") is None:
            payload.pop("definition", None)
        return payload

    def _clean_connection(self, connection: dict[str, Any]) -> dict[str, Any]:
        fields = {field.name: field for field in self.definition.connection}
        unknown = sorted(set(connection) - set(fields))
        if unknown:
            raise ValueError(f"unknown connection field {unknown[0]!r}")
        cleaned: dict[str, Any] = {}
        for name, field in fields.items():
            text = field.clean(connection.get(name)) if not field.secret else str(connection.get(name) or "").strip()
            if field.kind == "email" and text and "@" not in text:
                raise ValueError(f"{name} must be an email address")
            if field.kind == "url" and text and not text.startswith("https://"):
                raise ValueError(f"{name} must start with https://")
            if field.required and not field.secret and not text:
                raise ValueError(f"{name} is required")
            cleaned[name] = text
        return cleaned

    def _scope_resets(self, before: dict, after: dict) -> bool:
        names = self.definition.scope_resets_checkpoint
        if names == "all":
            names = [spec.name for spec in self.definition.filters]
        return any(before.get(name) != after.get(name) for name in names)
