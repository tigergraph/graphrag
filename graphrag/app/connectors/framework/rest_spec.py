"""How a definition describes a REST source and maps its replies to records.

Every value marked "template" uses the language of ``expr.py``.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


class Paging(BaseModel):
    """How to reach the next page of a reply.

    ``next_url``: fields holding the full URL of the next page (the first
    one set is used). ``cursor``: a field holding a token, sent back as the
    query parameter ``cursor_param`` (a token that is itself a URL is
    followed as one). ``more`` and ``stop`` are fields saying whether
    another page follows.
    """

    next_url: list[str] = Field(default_factory=list)
    cursor: str | None = None
    cursor_param: str | None = None
    more: str | None = None
    stop: str | None = None

    @model_validator(mode="after")
    def cursor_needs_param(self) -> "Paging":
        if self.cursor and not self.cursor_param:
            raise ValueError("paging: a cursor needs cursor_param")
        return self


class Call(BaseModel):
    method: Literal["GET", "POST"] = "GET"
    path: str  # template
    params: dict[str, Any] = Field(default_factory=dict)  # templates
    json_body: dict[str, Any] | None = None  # templates
    # Where the list of items is in the reply, or the one value (``result``).
    items: str | None = None
    result: str | None = None
    paging: Paging | None = None
    # For a call with ``{$ids}``: how many ids go in one request.
    batch: int | None = Field(default=None, ge=1, le=1000)
    # Statuses that mean "nothing here" and give an empty reply.
    empty_on: list[int] = Field(default_factory=list)
    # Try the next call of a list when this one answers one of these.
    fallback_on: list[int] = Field(default_factory=list)
    # Make this call only when the condition holds.
    when: str | None = None


class ChildCall(Call):
    """Records fetched per root record (a ticket's comments)."""

    workers: int = Field(default=1, ge=1, le=32)
    # "incomplete": write the record without these and fetch it again next
    # run; "fail": the record's write fails.
    on_error: Literal["incomplete", "fail"] = "incomplete"


class Lookup(Call):
    """Rows fetched by id once per batch of records (users, groups)."""

    key: str = "id"
    ids_from: list[str] = Field(default_factory=list)  # templates


class Resolve(Call):
    """How a filter's entered values (emails, names) become ids."""

    match: str  # field compared with the value, ignoring case
    id: str = "id"


class CountSpec(Call):
    """The count shown before a sync. ``terms`` build ``{$query}`` from the
    pushed-down filters: one term per value, with ``$value`` and ``$sign``
    ("-" when excluding), or ``$after`` / ``$before`` for a range."""

    base: str = ""
    terms: dict[str, str] = Field(default_factory=dict)
    join: str = " "


class LinkEnd(BaseModel):
    type: str
    id: str  # template over the link row


class LinksSpec(BaseModel):
    """Links to another connector's records from an inventory the source
    keeps (Zendesk's Jira-integration links). The first call that works is
    used. Each row gives a source and a target; for every source of this
    account the stored edges are replaced by the inventory's."""

    calls: list[Call]
    edge: str
    source: LinkEnd
    target: LinkEnd
    # The start of this account's source ids, so another account's records
    # are never touched (template).
    source_prefix: str
    valid: dict[str, str] = Field(default_factory=dict)  # field -> regex
    # Attributes of a target written only when it is missing (templates).
    stub: dict[str, str] = Field(default_factory=dict)


class AuthSpec(BaseModel):
    kind: Literal["basic_email_token", "bearer", "api_key_header", "none"] = "none"
    username: str = ""  # template
    secret: str = ""  # template
    header: str = ""


class TestSpec(Call):
    # Account fields to show after a successful test (templates).
    show: dict[str, str] = Field(default_factory=dict)


class RestSpec(BaseModel):
    base_url: str  # template
    auth: AuthSpec = Field(default_factory=AuthSpec)
    test: TestSpec
    count: CountSpec | None = None
    list: Call
    # A range filter whose ``after`` is the start of a first run.
    since_filter: str | None = None
    fetch: Call | None = None
    key: str = "id"  # template: the source id of a root record
    children: dict[str, ChildCall] = Field(default_factory=dict)
    lookups: dict[str, Lookup] = Field(default_factory=dict)
    resolve: dict[str, Resolve] = Field(default_factory=dict)
    choices: dict[str, Call] = Field(default_factory=dict)
    links: LinksSpec | None = None
    timeout_seconds: float = Field(default=30.0, gt=0, le=300)


class RecordMap(BaseModel):
    """How one vertex type is read from a root record and its children.

    ``each`` is the list to map (``""`` for the root itself, ``comments``,
    ``audits[].events[]``; unset for a record made only by edges), ``where`` keeps some of them, ``attributes``
    gives the attribute values, ``text`` the lines of the record's text and
    ``hash`` the values whose change means the text must be written again.
    """

    # None: the record is only made where an edge names it (a person).
    each: str | None = None
    where: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)  # templates
    # Attributes left out when empty, so a missing value never overwrites one
    # another connector stored.
    omit_empty: list[str] = Field(default_factory=list)
    text: list[Any] = Field(default_factory=list)  # templates
    hash: dict[str, Any] = Field(default_factory=dict)  # templates


class EdgeEnd(BaseModel):
    """``root``, ``item`` (the item being mapped, as ``record``), or the
    object at ``from`` mapped as ``record``."""

    record: str | None = None
    ref: Literal["root", "item", "from"] = "item"
    from_: str | None = Field(default=None, alias="from")

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def consistent(self) -> "EdgeEnd":
        if self.from_ is not None:
            self.ref = "from"
        if self.ref != "root" and not self.record:
            raise ValueError("an edge end needs record unless it is root")
        return self


class EdgeMap(BaseModel):
    each: str = ""
    where: str | None = None
    source: EdgeEnd
    target: EdgeEnd
