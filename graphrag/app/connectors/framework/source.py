"""A configured data source: one account of one connector type."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator

SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class SyncState(BaseModel):
    overlap_seconds: int = Field(default=120, ge=0, le=3600)
    # The newest record time written, or the source's own resume cursor.
    checkpoint: datetime | None = None
    # The source id of the record the checkpoint came from, shown in the UI.
    last_key: str | None = None
    cursor: str | None = None
    # Source ids of records whose write failed; retried first next run.
    failed_ids: list[str] = Field(default_factory=list)
    # Source ids of records written without all their children; fetched
    # again next run.
    pending_ids: list[str] = Field(default_factory=list)
    last_tested_at: datetime | None = None
    last_started_at: datetime | None = None
    last_completed_at: datetime | None = None
    last_error: str | None = None
    last_link_error: str | None = None
    last_record_count: int = Field(default=0, ge=0)
    progress_checked: int = Field(default=0, ge=0)
    progress_written: int = Field(default=0, ge=0)
    progress_phase: str | None = None
    # Anything an adapter needs to keep between runs.
    extra: dict[str, Any] = Field(default_factory=dict)

    def unused(self) -> bool:
        """True for a draft that never connected or wrote anything."""
        return (
            self.last_tested_at is None
            and self.checkpoint is None
            and self.last_record_count == 0
        )

    def reset_position(self) -> None:
        self.checkpoint = None
        self.last_key = None
        self.cursor = None
        self.failed_ids = []
        self.pending_ids = []


class DataSource(BaseModel):
    id: str
    type: str
    enabled: bool = True
    display_name: str = Field(min_length=1, max_length=100)
    connection: dict[str, Any] = Field(default_factory=dict)
    scope: dict[str, Any] = Field(default_factory=dict)
    sync: SyncState = Field(default_factory=SyncState)
    # Only a custom connector carries its definition with the source.
    definition: dict[str, Any] | None = None

    @field_validator("id")
    @classmethod
    def valid_id(cls, value: str) -> str:
        value = value.strip()
        if not SOURCE_ID_RE.fullmatch(value):
            raise ValueError("id must be 1-64 characters using letters, numbers, '_' or '-'")
        return value

    @field_validator("display_name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        return value.strip()
