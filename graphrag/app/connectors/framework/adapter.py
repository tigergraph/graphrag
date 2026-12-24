"""What a connector implements: the calls that differ per source."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterator, Protocol

from .records import RecordBundle
from .source import SyncState


@dataclass
class Page:
    """One page of root records from the source, oldest first."""

    records: list[dict[str, Any]]
    cursor: str | None = None


@dataclass
class Links:
    """References from this connector's records to others, read from an
    inventory the source keeps (Zendesk's Jira-integration links).

    ``references`` maps each source vertex id to the values naming each
    target (``{"key": "ABC-1"}``), resolved by the target type's
    recognizer. The engine replaces the ``inventory`` references of every
    source vertex whose id starts with ``source_prefix`` (this account) by
    the inventory's, so a link removed upstream goes too.
    """

    source_type: str
    target_type: str
    source_prefix: str
    references: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    skipped: int = 0


class SourceAdapter(Protocol):
    def test_connection(self) -> dict[str, Any]:
        """Call the source with the saved credentials; return account info."""

    def choices(self, filter_name: str) -> list[dict[str, str]]:
        """Values to pick for a filter (projects, spaces): ``[{value, label}]``."""

    def count(self, pushdown: dict[str, Any], since: datetime | None) -> int | None:
        """How many root records the filters select, or None if unknown."""

    def resolve(self, values: dict[str, list[str]]) -> dict[str, set[str]]:
        """Ids for the values of ``resolve`` filters (emails to user ids)."""

    def iter_pages(self, pushdown: dict[str, Any], since: datetime | None, state: SyncState) -> Iterator[Page]:
        """Root records changed since ``since``, page by page, oldest first."""

    def fetch(self, keys: list[str]) -> list[dict[str, Any]]:
        """Root records by source id; ids the source no longer has are left out."""

    def record_key(self, record: dict[str, Any]) -> str:
        """The source id of a root record."""

    def record_updated(self, record: dict[str, Any]) -> datetime | None:
        """When a root record last changed, for the checkpoint."""

    def to_bundles(self, records: list[dict[str, Any]]) -> list[RecordBundle]:
        """Graph records and text for root records, fetching their children."""

    def links(self) -> Links | None:
        """Links to other connectors' records, after a sync; None if the
        connector keeps no link inventory."""

    def close(self) -> None:
        """Release the HTTP client."""
