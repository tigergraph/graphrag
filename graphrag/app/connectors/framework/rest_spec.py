"""How a definition describes a REST source and maps its replies to records.

Every value marked "template" uses the language of ``expr.py``.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, model_validator

from .spec_base import Spec


class Paging(Spec):
    """How to reach the next page of a reply.

    ``next_url``: fields holding the URL of the next page (the first one
    set is used); a link relative to the host is fine. ``cursor``: a field holding a token, or a template
    over the reply (``{messages|last|get:id}``: the last item's id, for an
    API that pages from an anchor), sent back as the query parameter
    ``cursor_param`` (a token that is itself a URL is followed as one). ``more`` and ``stop`` are fields saying whether
    another page follows.
    """

    next_url: list[str] = Field(default_factory=list)
    cursor: str | None = None
    cursor_param: str | None = None
    # Where the cursor goes back: a query parameter, or a field of the JSON
    # body (a POST search).
    cursor_in: Literal["params", "body"] = "params"
    # Send the call's other parameters again with the cursor (a search that
    # needs its query on every page); otherwise the cursor is sent alone.
    keep_params: bool = False
    more: str | None = None
    stop: str | None = None
    # Offset paging: the parameter holding the index of the first item
    # (``startAt``), advanced by the items read until ``total`` (a field of
    # the reply) is reached or a page comes back empty.
    offset_param: str | None = None
    total: str | None = None
    # Page-number paging: the parameter holding the page number, raised by
    # one until a page comes back empty (or ``stop`` / ``more`` says so).
    page_param: str | None = None

    @model_validator(mode="after")
    def cursor_needs_param(self) -> "Paging":
        if self.cursor and not self.cursor_param:
            raise ValueError("paging: a cursor needs cursor_param")
        if self.total and not self.offset_param:
            raise ValueError("paging: total needs offset_param")
        return self


class QuerySpec(Spec):
    """Builds ``{$query}``, text in the source's own query language (CQL,
    JQL, a search string), from the pushed-down filters.

    ``terms`` gives one template per filter. A template that uses
    ``$values`` is rendered once with the list of values; otherwise once per
    value with ``$value``. Both get ``$sign`` ("-" when excluding) and
    ``$mode``. A range filter's template gets ``$after`` and ``$before``.
    ``since`` is added when the run starts from a time (``$since``).
    The parts are joined by ``join``; ``suffix`` ends the query (an order).
    """

    base: str = ""
    terms: dict[str, str] = Field(default_factory=dict)
    since: str = ""
    join: str = " "
    suffix: str = ""


class Call(Spec):
    method: Literal["GET", "POST"] = "GET"
    path: str  # template
    # Templates. A value written as a JSON object, or a list of objects,
    # is rendered inside and sent as JSON text.
    params: dict[str, Any] = Field(default_factory=dict)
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
    # Builds {$query} from the filters (see QuerySpec).
    query: QuerySpec | None = None
    # Fields set on every item of the reply (which call an item came from).
    set_fields: dict[str, Any] = Field(default_factory=dict)


class ChildCall(Call):
    """Records fetched per root record (a ticket's comments)."""

    workers: int = Field(default=1, ge=1, le=32)
    # The reply is one object (the record's full form), kept as a dict
    # rather than a list.
    single: bool = False
    # "incomplete": write the record without these and fetch it again next
    # run; "fail": the record's write fails.
    on_error: Literal["incomplete", "fail"] = "incomplete"
    # The record already holds the first page of the list (``inline``) and
    # its full size (``inline_total``): the call is made only when that page
    # is not the whole list.
    inline: str | None = None
    inline_total: str | None = None
    # One call for a whole batch of records (``{$ids}``, ``{$id_list}``)
    # instead of one per record. ``group_by`` gives, per reply item, the
    # record it belongs to, compared with ``record_key`` of each record;
    # ``flatten`` is the list inside an item that is kept (an item can come
    # back in parts over several pages).
    group_by: str | None = None
    record_key: str = "{id}"
    flatten: str | None = None


class Lookup(Call):
    """Rows fetched by id once per batch of records (users, groups)."""

    key: str = "id"
    ids_from: list[str] = Field(default_factory=list)  # templates


class Resolve(Call):
    """How a filter's entered values (emails, names) become ids."""

    match: str  # field compared with the value, ignoring case
    id: str = "id"


class CountSpec(Call):
    """The count shown before a sync; ``query`` builds ``{$query}``."""


class ChoiceCall(Call):
    """Values to pick for a filter (spaces, projects), read from the source."""

    value: str = "{id}"  # template over a row
    label: str = "{name}"  # template over a row


class TouchedSpec(Call):
    """Root records changed only through a child (a new comment does not
    change its page's time). Called after the main pass with ``{$since}``;
    ``key`` is the root record's source id in each item."""

    key: str  # template
    where: str | None = None


class GraphTable(Spec):
    """Values already stored on the graph: ``attribute`` of every
    ``vertex_type`` vertex whose ``require`` attribute is set."""

    vertex_type: str
    attribute: str
    require: str | None = None


class TableSpec(Spec):
    """A lookup table loaded once per run (``@name`` in templates): the
    ``key`` of each row of the first call that works, plus values stored on
    the graph. A table that cannot be read is left empty."""

    calls: list[Call] = Field(default_factory=list)
    # Template over a row; a list gives the first that is not empty (rows
    # from the source and from the graph have different fields).
    key: str | list[str] = "{id}"
    graph: GraphTable | None = None


class LinkEnd(Spec):
    type: str
    id: str  # template over the link row


class LinkTarget(Spec):
    """The record a link row names: its type and the values of that type's
    recognizer groups (templates over the row). The target connector's
    definition turns them into its id."""

    type: str
    values: dict[str, str]


class LinksSpec(Spec):
    """References to other records from an inventory the source keeps
    (Zendesk's Jira-integration links). The first call that works is used.
    Each row gives a source and a target; for every source of this account
    the stored inventory references are replaced by the inventory's."""

    calls: list[Call]
    source: LinkEnd
    target: LinkTarget
    # The start of this account's source ids, so another account's records
    # are never touched (template).
    source_prefix: str
    valid: dict[str, str] = Field(default_factory=dict)  # field -> regex


class AuthSpec(Spec):
    kind: Literal["basic_email_token", "bearer", "api_key_header", "none"] = "none"
    username: str = ""  # template
    secret: str = ""  # template
    header: str = ""


class TestSpec(Call):
    # Account fields to show after a successful test (templates).
    show: dict[str, str] = Field(default_factory=dict)


class RestSpec(Spec):
    base_url: str  # template
    auth: AuthSpec = Field(default_factory=AuthSpec)
    test: TestSpec
    # Values read once per run and used as ``$name`` (the account's time
    # zone); ``result`` is the field kept. A call that fails gives "".
    variables: dict[str, Call] = Field(default_factory=dict)
    count: CountSpec | None = None
    list: Call
    # A range filter whose ``after`` is the start of a first run.
    since_filter: str | None = None
    fetch: Call | None = None
    touched: TouchedSpec | None = None
    key: str = "{id}"  # template: the source id of a root record
    children: dict[str, ChildCall] = Field(default_factory=dict)
    lookups: dict[str, Lookup] = Field(default_factory=dict)
    resolve: dict[str, Resolve] = Field(default_factory=dict)
    choices: dict[str, ChoiceCall] = Field(default_factory=dict)
    tables: dict[str, TableSpec] = Field(default_factory=dict)
    links: LinksSpec | None = None
    timeout_seconds: float = Field(default=30.0, gt=0, le=300)


class RecordMap(Spec):
    """How one vertex type is read from a root record and its children.

    ``each`` is the list to map (``""`` for the root itself, ``comments``,
    ``audits[].events[]``; unset for a record made only by edges), ``where`` keeps some of them, ``attributes``
    gives the attribute values, ``text`` the lines of the record's text and
    ``hash`` the values whose change means the text must be written again.
    """

    # None: the record is only made where an edge names it (a person).
    # A list maps every list it names (footer and inline comments).
    each: str | list[str] | None = None
    where: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)  # templates
    # Attributes left out when empty, so a missing value never overwrites one
    # another connector stored.
    omit_empty: list[str] = Field(default_factory=list)
    # Lines of text (templates). A line may be ``{"when": condition,
    # "text": template}``, kept only when the condition holds.
    text: list[Any] = Field(default_factory=list)
    hash: dict[str, Any] = Field(default_factory=dict)  # templates
    # A first line every chunk starts with ("Issue: ABC-1"), so a chunk
    # found alone still names its record.
    chunk_lead: str | None = None


class EdgeEnd(Spec):
    """``root``, ``item`` (the item being mapped, as ``record``), or the
    object at ``from`` mapped as ``record``."""

    record: str | None = None
    ref: Literal["root", "item", "from"] = "item"
    # A template, or a list of them: the first that is set is used.
    from_: str | list[str] | None = Field(default=None, alias="from")
    # Or the object built from fields of the item (templates), for a source
    # that keeps a person's name and email in separate fields of the record.
    values: dict[str, Any] | None = None

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def consistent(self) -> "EdgeEnd":
        if self.from_ is not None or self.values is not None:
            self.ref = "from"
        if self.ref != "root" and not self.record:
            raise ValueError("an edge end needs record unless it is root")
        for template in [self.from_] if isinstance(self.from_, str) else self.from_ or []:
            if "{" not in template:
                raise ValueError(f"from is a template: write {{{template}}} to read the field {template}")
        return self


class EdgeMap(Spec):
    """Where an edge is found. ``each`` is a path, a list of paths, or a
    template giving a list (links found in text). ``stored_only`` names an
    end that must already be on the graph: the edge is written only then,
    and that end is never created (a person's organization)."""

    each: str | list[str] = ""
    where: str | None = None
    source: EdgeEnd
    target: EdgeEnd
    stored_only: Literal["source", "target"] | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)  # templates
