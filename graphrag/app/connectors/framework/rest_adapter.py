"""The one source adapter: calls a REST source and maps its replies to graph
records, all as the connector's definition (``api`` and each record's
``map``) describes. No connector has code of its own."""

from __future__ import annotations

import json

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

from .adapter import Links, Page
from .definition import ConnectorDefinition, RecordSpec
from .expr import (
    Scope,
    _time,
    as_text,
    check,
    expand,
    read,
    render,
    render_id,
    render_id_option,
    render_text,
    render_tree,
    walk,
)
from .http import ApiError, RestClient
from .records import EdgeRecord, RecordBundle, TextUnit, VertexRecord, content_hash, make_chunks
from .rest_spec import Call, EdgeEnd, QuerySpec
from .source import DataSource, SyncState

logger = logging.getLogger(__name__)

MAX_PAGES = 100_000
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _whole_text(text: str) -> list[str]:
    return [text]


class RestAdapter:
    def __init__(
        self,
        definition: ConnectorDefinition,
        source: DataSource,
        *,
        chunk: Callable[[str], list[str]] | None = None,
        transport=None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if definition.api is None:
            raise ValueError(f"{definition.label} has no api section")
        self.definition = definition
        self.api = definition.api
        self.source = source
        self.chunk = chunk or _whole_text
        self.scope = Scope(None, {"conn": dict(source.connection), "chunk_size": getattr(self.chunk, "size", 0)})
        self._variables_read = False
        self._graph = None
        self._table_cache: dict[str, dict[str, Any]] | None = None
        auth = self.api.auth
        self.client = RestClient(
            render_text(self.api.base_url, self.scope),
            label=definition.label,
            auth=auth.kind,
            username=render_text(auth.username, self.scope),
            secret=render_text(auth.secret, self.scope),
            header=auth.header,
            timeout=self.api.timeout_seconds,
            transport=transport,
            sleep=sleep,
        )

    # -- calls -------------------------------------------------------------

    def _read_variables(self) -> None:
        """The definition's ``variables``, read once (the account's time
        zone); one that cannot be read is ""."""
        if self._variables_read:
            return
        self._variables_read = True
        for name, call in self.api.variables.items():
            try:
                value = self._value(call, self.scope)
            except Exception as exc:
                logger.warning("%s: the %s value could not be read: %s", self.source.id, name, exc)
                value = ""
            self.scope.variables[name] = "" if value is None else value

    def _replies(self, call: Call, scope: Scope) -> Iterator[Any]:
        """Each reply of a call, following its paging."""
        self._read_variables()
        if call.query is not None:
            variables = scope.variables
            query = self._query(call.query, variables.get("pushdown") or {}, variables.get("since"))
            scope = scope.child(scope.item, query=query)
        path = render_text(call.path, scope)
        params = _clean(render_tree(call.params, scope)) if call.params else None
        body = render_tree(call.json_body, scope) if call.json_body is not None else None
        seen: set[tuple] = set()
        for _ in range(MAX_PAGES):
            marker = (path, repr(sorted((params or {}).items())), repr(body))
            if marker in seen:
                return
            seen.add(marker)
            try:
                reply = self.client.request(call.method, path, params=params, json=body)
            except ApiError as exc:
                if exc.status_code in call.empty_on:
                    return
                raise
            yield reply
            paging = call.paging
            if paging is None:
                return
            if paging.page_param:
                if not _reply_items(call, reply) or (paging.stop and walk(reply, paging.stop)):
                    return
                if paging.more and walk(reply, paging.more) is not None and not walk(reply, paging.more):
                    return
                params = {**(params or {}), paging.page_param: int((params or {}).get(paging.page_param) or 1) + 1}
                continue
            if not isinstance(reply, dict) and not paging.offset_param:
                return
            if paging.offset_param:
                count = len(_reply_items(call, reply))
                start = int((params or {}).get(paging.offset_param) or 0) + count
                total = walk(reply, paging.total) if paging.total else None
                if count == 0 or (total is not None and start >= int(total or 0)):
                    return
                if paging.stop and walk(reply, paging.stop):
                    return
                params = {**(params or {}), paging.offset_param: start}
                continue
            if paging.stop and walk(reply, paging.stop):
                return
            if paging.more and walk(reply, paging.more) is not None and not walk(reply, paging.more):
                return
            next_url = next(
                (link for link in (self._link(reply, field, scope) for field in paging.next_url) if link),
                None,
            )
            if next_url:
                path, params = str(next_url), None
                continue
            # A field of the reply, or a template over it ("{messages|last|get:id}").
            cursor = self._link(reply, paging.cursor, scope) if paging.cursor else None
            if not cursor:
                return
            cursor = str(cursor)
            if paging.cursor_in == "body":
                body = {**(body or {}), paging.cursor_param: cursor}
            elif cursor.startswith(("http://", "https://")):
                path, params = cursor, None
            elif paging.keep_params:
                # The other parameters (the query) go with the cursor again.
                params = {**(params or {}), paging.cursor_param: cursor}
            else:
                params = {paging.cursor_param: cursor}

    def _items(self, call: Call, scope: Scope) -> list[Any]:
        found: list[Any] = []
        for reply in self._replies(call, scope):
            found.extend(_reply_items(call, reply))
        return found

    @staticmethod
    def _link(reply: Any, field: str, scope: Scope) -> Any:
        """A next-page link: a field of the reply, or a template over it."""
        if "{" in field:
            return render_id(field, Scope(reply, scope.variables))
        return walk(reply, field)

    def _query(self, spec: QuerySpec, pushdown: dict[str, Any], since: Any) -> str:
        """``{$query}`` in the source's query language from the filters."""
        terms = [render_text(spec.base, self.scope)] if spec.base else []
        for flt in self.definition.filters:
            template = spec.terms.get(flt.name)
            value = pushdown.get(flt.name)
            if template is None or value in (None, "", [], {}):
                continue
            if flt.op == "range":
                variables = {"after": value.get("after"), "before": value.get("before")}
                term = render_id(template, self.scope.child(None, **variables))
                if term:
                    terms.append(term)
                continue
            if flt.op == "query":
                terms.append(render_text(template, self.scope.child(None, value=value, values=[value])))
                continue
            mode = value.get("mode", "include") if isinstance(value, dict) else "include"
            sign = "-" if mode == "exclude" else ""
            values = value["values"] if isinstance(value, dict) else value
            if isinstance(values, str):
                values = [values]
            if "$values" in template:
                terms.append(render_text(template, self.scope.child(None, values=list(values), sign=sign, mode=mode)))
                continue
            for item in values:
                terms.append(render_text(template, self.scope.child(None, value=item, sign=sign, mode=mode)))
        if spec.since and since not in (None, ""):
            terms.append(render_text(spec.since, self.scope.child(None, since=since)))
        query = spec.join.join(term for term in terms if term)
        return f"{query}{spec.suffix}" if spec.suffix else query

    def _value(self, call: Call, scope: Scope) -> Any:
        for reply in self._replies(call, scope):
            return walk(reply, call.result) if call.result else reply
        return None

    def _by_ids(self, call: Call, ids: list[str]) -> list[Any]:
        ids = list(dict.fromkeys(str(value) for value in ids if value not in (None, "")))
        size = call.batch or len(ids) or 1
        found: list[Any] = []
        for start in range(0, len(ids), size):
            batch = ids[start : start + size]
            found.extend(self._items(call, self.scope.child(None, ids=",".join(batch), id_list=batch)))
        return found

    # -- SourceAdapter -----------------------------------------------------

    def test_connection(self) -> dict[str, Any]:
        test = self.api.test
        account = self._value(test, self.scope)
        shown = {name: render(template, Scope(account)) for name, template in test.show.items()}
        link_error = None
        if self.api.links is not None:
            try:
                self._link_rows(first_page_only=True)
            except ApiError as exc:
                link_error = str(exc)
        return {"account": shown, "link_error": link_error}

    def choices(self, filter_name: str) -> list[dict[str, str]]:
        call = self.api.choices.get(filter_name)
        if call is None:
            raise KeyError(filter_name)
        choices: list[dict[str, str]] = []
        seen: set[str] = set()
        for row in self._items(call, self.scope):
            if not isinstance(row, dict):
                continue
            row_scope = Scope(row, self.scope.variables)
            value = render_text(call.value, row_scope)
            if value and value not in seen:
                seen.add(value)
                choices.append({"value": value, "label": render_text(call.label, row_scope) or value})
        return choices

    def count(self, pushdown: dict[str, Any], since: datetime | None = None) -> int | None:
        spec = self.api.count
        if spec is None:
            return None
        result = self._value(spec, self.scope.child(None, pushdown=pushdown, since=since))
        try:
            return int(result or 0)
        except (TypeError, ValueError):
            return None

    def resolve(self, values: dict[str, list[str]]) -> dict[str, set[str]]:
        found: dict[str, set[str]] = {}
        for name, entered in values.items():
            spec = self.api.resolve.get(name)
            if spec is None:
                raise KeyError(f"no resolve call for filter {name!r}")
            ids: set[str] = set()
            missing: list[str] = []
            for value in entered:
                rows = self._items(spec, self.scope.child(None, value=value))
                hits = [
                    as_text(walk(row, spec.id))
                    for row in rows
                    if isinstance(row, dict)
                    and as_text(walk(row, spec.match)).strip().casefold() == value.casefold()
                    and walk(row, spec.id) is not None
                ]
                if not hits:
                    missing.append(value)
                ids.update(hits)
            if missing:
                logger.warning("%s: no match for the %s filter values %s", self.source.id, name, ", ".join(missing))
            found[name] = ids
        return found

    def iter_pages(self, pushdown: dict[str, Any], since: datetime | None, state: SyncState) -> Iterator[Page]:
        start = since
        if start is None and self.api.since_filter:
            bounds = self.source.scope.get(self.api.since_filter) or {}
            start = _time(bounds.get("after")) if isinstance(bounds, dict) else None
        scope = self.scope.child(None, since=start, pushdown=pushdown)
        call = self.api.list
        for reply in self._replies(call, scope):
            records = [item for item in _reply_items(call, reply) if isinstance(item, dict)]
            records.sort(key=lambda record: (self.record_updated(record) or _EPOCH, self.record_key(record)))
            yield Page(records)

    def fetch(self, keys: list[str]) -> list[dict[str, Any]]:
        if self.api.fetch is None:
            return []
        return [row for row in self._by_ids(self.api.fetch, keys) if isinstance(row, dict)]

    def touched(self, pushdown: dict[str, Any], since: datetime | None) -> list[str]:
        """Source ids of root records changed since ``since`` only through a
        child (a new comment); empty on a first run, which reads everything."""
        spec = self.api.touched
        if spec is None or since is None:
            return []
        keys: list[str] = []
        for item in self._items(spec, self.scope.child(None, since=since, pushdown=pushdown)):
            item_scope = Scope(item, self.scope.variables)
            if not check(spec.where, item_scope):
                continue
            key = render_text(spec.key, item_scope)
            if key:
                keys.append(key)
        return list(dict.fromkeys(keys))

    def use_graph(self, graph) -> None:
        """The graph, for tables of values already stored on it."""
        self._graph = graph
        self._table_cache = None

    def record_key(self, record: dict[str, Any]) -> str:
        return render_text(self.api.key, Scope(record))

    def record_updated(self, record: dict[str, Any]) -> datetime | None:
        try:
            return _time(walk(record, self.definition.checkpoint.field))
        except ValueError:
            return None

    def to_bundles(self, records: list[dict[str, Any]]) -> list[RecordBundle]:
        records = [dict(record) for record in records]
        incomplete: set[str] = set()
        failed: dict[str, str] = {}
        for name, call in self.api.children.items():
            self._fetch_children(name, call, records, incomplete, failed)
        lookups = {**self._tables(), **self._lookups(records)}
        bundles: list[RecordBundle] = []
        for record in records:
            key = self.record_key(record)
            if key in failed:
                bundles.append(_failed_bundle(self.definition, key, failed[key]))
                continue
            try:
                bundles.append(self._bundle(record, key, lookups, complete=key not in incomplete))
            except Exception as exc:
                logger.warning("%s: mapping record %s failed", self.source.id, key, exc_info=True)
                bundles.append(_failed_bundle(self.definition, key, str(exc)))
        return bundles

    def links(self) -> Links | None:
        spec = self.api.links
        if spec is None:
            return None
        rows = self._link_rows()
        result = Links(
            source_type=spec.source.type,
            target_type=spec.target.type,
            source_prefix=render_text(spec.source_prefix, self.scope),
        )
        for row in rows:
            if not isinstance(row, dict) or not all(
                re.fullmatch(pattern, as_text(walk(row, field)).strip()) for field, pattern in spec.valid.items()
            ):
                result.skipped += 1
                continue
            row_scope = self.scope.child(row)
            source_id = render_text(spec.source.id, row_scope)
            values = {name: render_text(value, row_scope) for name, value in spec.target.values.items()}
            if not source_id or not all(values.values()):
                result.skipped += 1
                continue
            found = result.references.setdefault(source_id, [])
            if values not in found:
                found.append(values)
        return result

    def close(self) -> None:
        self.client.close()

    # -- helpers -----------------------------------------------------------

    def _link_rows(self, first_page_only: bool = False) -> list[Any]:
        spec = self.api.links
        last: ApiError | None = None
        for call in spec.calls:
            if not check(call.when, self.scope):
                continue
            try:
                if first_page_only:
                    reply = next(iter(self._replies(call, self.scope)), None)
                    items = walk(reply, call.items) if call.items else reply
                    return list(items or []) if isinstance(items, list) else []
                return self._items(call, self.scope)
            except ApiError as exc:
                if exc.status_code not in call.fallback_on:
                    raise
                last = exc
        if last is not None:
            raise last
        return []

    def _fetch_children(self, name, call, records, incomplete, failed) -> None:
        if call.group_by:
            self._fetch_batch_children(name, call, records, incomplete, failed)
            return

        def load(record: dict[str, Any]) -> Any:
            if call.inline:
                first = walk(record, call.inline)
                total = walk(record, call.inline_total) if call.inline_total else None
                if isinstance(first, list):
                    try:
                        whole = total is None or len(first) >= int(total)
                    except (TypeError, ValueError):
                        whole = True
                    if whole:
                        return list(first)
            scope = self.scope.child(record, id=self.record_key(record), root=record)
            items = self._items(call, scope)
            if call.single:
                return next((item for item in items if isinstance(item, dict)), {})
            return items

        with ThreadPoolExecutor(max_workers=min(call.workers, max(1, len(records)))) as pool:
            futures = [(record, pool.submit(load, record)) for record in records]
            for record, future in futures:
                key = self.record_key(record)
                try:
                    record[name] = future.result()
                except Exception as exc:
                    logger.warning("%s: %s of record %s failed: %s", self.source.id, name, key, exc)
                    record[name] = {} if call.single else []
                    if call.on_error == "fail":
                        failed[key] = f"{name}: {exc}"
                    else:
                        incomplete.add(key)

    def _fetch_batch_children(self, name, call, records, incomplete, failed) -> None:
        """One call per batch of records; each reply item goes to the record
        ``group_by`` names."""
        by_key: dict[str, list[dict[str, Any]]] = {}
        for record in records:
            record[name] = []
            match = render_text(call.record_key, Scope(record, self.scope.variables))
            if match:
                by_key.setdefault(match, []).append(record)
        try:
            items = self._by_ids(call, list(by_key))
        except Exception as exc:
            logger.warning("%s: %s of %s records failed: %s", self.source.id, name, len(records), exc)
            for record in records:
                key = self.record_key(record)
                if call.on_error == "fail":
                    failed[key] = f"{name}: {exc}"
                else:
                    incomplete.add(key)
            return
        for item in items:
            owner = render_text(call.group_by, Scope(item, self.scope.variables))
            for record in by_key.get(owner, []):
                if call.flatten:
                    found = walk(item, call.flatten)
                    record[name].extend(found if isinstance(found, list) else [])
                else:
                    record[name].append(item)

    def _tables(self) -> dict[str, dict[str, Any]]:
        """The ``tables`` of the definition, loaded once per run."""
        if self._table_cache is not None:
            return self._table_cache
        tables: dict[str, dict[str, Any]] = {}
        for name, spec in self.api.tables.items():
            rows: dict[str, Any] = {}
            for call in spec.calls:
                if not check(call.when, self.scope):
                    continue
                try:
                    for row in self._items(call, self.scope):
                        key = render_text(spec.key, Scope(row, self.scope.variables))
                        if key:
                            rows.setdefault(key, row)
                    break
                except ApiError as exc:
                    logger.warning("%s: the %s table could not be read: %s", self.source.id, name, exc)
            if spec.graph is not None and self._graph is not None:
                try:
                    for value in self._graph.attribute_values(spec.graph.vertex_type, spec.graph.attribute, spec.graph.require):
                        key = render_text(spec.key, Scope({spec.graph.attribute: value}, self.scope.variables))
                        if key:
                            rows.setdefault(key, {spec.graph.attribute: value})
                except Exception as exc:
                    logger.warning("%s: the %s table could not be read from the graph: %s", self.source.id, name, exc)
            tables[name] = rows
        self._table_cache = tables
        return tables

    def _lookups(self, records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        tables: dict[str, dict[str, Any]] = {}
        for name, call in self.api.lookups.items():
            ids: list[str] = []
            for record in records:
                scope = self.scope.child(record, root=record)
                for source in call.ids_from:
                    ids.extend(_collect(scope, source))
            rows = self._by_ids(call, ids) if ids else []
            tables[name] = {as_text(walk(row, call.key)): row for row in rows if isinstance(row, dict)}
        return tables

    def _bundle(self, record, key, lookups, *, complete: bool) -> RecordBundle:
        definition = self.definition
        root = definition.root
        root_scope = Scope(record, {**self.scope.variables, "root": record}, lookups)
        root_id = render_id(root.id_template, root_scope)
        if not root_id:
            raise ValueError("the record has no id")
        vertices: dict[tuple[str, str], dict[str, Any]] = {}
        stubs: dict[tuple[str, str], dict[str, Any]] = {}
        aliases: dict[tuple[str, str], list[str]] = {}
        texts: list[TextUnit] = []
        raw_texts: list[str] = []
        children: dict[str, list[str]] = {child.name: [] for child in definition.children()}
        for spec in definition.records:
            if spec.map is None or spec.map.each is None:
                continue
            for item_scope in expand(root_scope, spec.map.each):
                if not check(spec.map.where, item_scope):
                    continue
                vertex_id = self._vertex(spec, item_scope, vertices, aliases)
                if not vertex_id:
                    continue
                if spec.role == "child":
                    children[spec.name].append(vertex_id)
                if spec.has_text:
                    unit, text = self._text(spec, vertex_id, item_scope, root.name, root_id)
                    texts.append(unit)
                    raw_texts.append(text)
        # Every text of the record, for edges found in text (links).
        root_scope.variables["texts"] = raw_texts
        edges: list[EdgeRecord] = []
        stored_only: list[tuple[EdgeRecord, str]] = []
        for edge in definition.edges:
            for edge_map in edge.map:
                for item_scope in expand(root_scope, edge_map.each):
                    if not check(edge_map.where, item_scope):
                        continue
                    ends = []
                    for side, end in (("source", edge_map.source), ("target", edge_map.target)):
                        create = edge_map.stored_only != side
                        link = side == "target" and bool(edge.target_id_template)
                        ends.append(
                            self._end(edge, end, item_scope, vertices, aliases, root.name, root_id, create=create, link=link, stubs=stubs)
                        )
                    source, target = ends
                    if not (source and target):
                        continue
                    attributes = {name: render(template, item_scope) for name, template in edge_map.attributes.items()}
                    attributes = {name: value for name, value in attributes.items() if value not in (None, "")}
                    found = EdgeRecord(source[0], source[1], edge.name, target[0], target[1], attributes)
                    if edge_map.stored_only:
                        stored_only.append((found, edge_map.stored_only))
                    else:
                        edges.append(found)
        return RecordBundle(
            key=key,
            root_type=root.name,
            root_id=root_id,
            vertices=[VertexRecord(vtype, vid, attributes) for (vtype, vid), attributes in vertices.items()],
            edges=_unique_edges(edges),
            texts=texts,
            children={name: list(dict.fromkeys(ids)) for name, ids in children.items()} if complete else {},
            updated=self.record_updated(record),
            complete=complete,
            aliases=aliases,
            stored_only_edges=stored_only,
            stubs=[VertexRecord(vtype, vid, attributes) for (vtype, vid), attributes in stubs.items()],
            mention_texts=raw_texts,
        )

    def _vertex(self, spec: RecordSpec, scope: Scope, vertices, aliases=None) -> str:
        vertex_id, option = render_id_option(spec.id_template, scope)
        if not vertex_id:
            return ""
        if option > 0 and spec.same_as and aliases is not None:
            others = [render_id(template, scope) for template in spec.same_as]
            others = [other for other in others if other and other != vertex_id]
            if others:
                aliases[(spec.name, vertex_id)] = others
        attributes: dict[str, Any] = {}
        types = {attribute.name: attribute.type for attribute in spec.attributes}
        mapping = spec.map
        for name, template in (mapping.attributes if mapping else {}).items():
            value = _typed(render(template, scope), types.get(name, "STRING"))
            if value in (None, "") and name in mapping.omit_empty:
                continue
            if value is not None:
                attributes[name] = value
        vertices.setdefault((spec.name, vertex_id), {}).update(attributes)
        return vertex_id

    def _text(self, spec: RecordSpec, vertex_id: str, scope: Scope, root_type: str, root_id: str) -> TextUnit:
        mapping = spec.map
        lines = []
        for line in mapping.text:
            if isinstance(line, dict):
                if not check(line.get("when"), scope):
                    continue
                line = line.get("text", "")
            lines.append(render_text(line, scope))
        text = "\n".join(line for line in lines if line)
        hashed = {name: render_text(value, scope) for name, value in mapping.hash.items()} or {"text": text}
        parent = (root_type, root_id) if spec.role == "child" else None
        pieces = self.chunk(text)
        lead = render_text(mapping.chunk_lead, scope).strip() if mapping.chunk_lead else ""
        if lead:
            pieces = [piece if not str(piece).strip() or str(piece).strip().startswith(lead) else f"{lead}\n{str(piece).strip()}" for piece in pieces]
        unit = TextUnit(spec.name, vertex_id, spec.ctype or spec.name.casefold(), content_hash(hashed), make_chunks(vertex_id, pieces), parent=parent)
        return unit, text

    def _end(
        self, edge, end: EdgeEnd, scope: Scope, vertices, aliases, root_type: str, root_id: str,
        *, create: bool = True, link: bool = False, stubs=None,
    ) -> tuple[str, str] | None:
        if end.ref == "root":
            return root_type, root_id
        if end.ref == "from":
            if end.values is not None:
                target = {name: render(value, scope) for name, value in end.values.items()}
                if all(value in (None, "", []) for value in target.values()):
                    return None
            else:
                target = render(end.from_, scope)
            if target in (None, "", []):
                return None
            if not isinstance(target, dict):
                target = {"id": target}
            scope = scope.child(target)
        if link or end.record not in self.definition.vertex_types():
            # A link: a record this source may not write (another
            # connector's, or one outside the chosen scope), named by its id
            # template. Its placeholder attributes go with the bundle; the
            # source's link mode decides whether a placeholder is written.
            vertex_id = render_id(edge.target_id_template, scope) if edge.target_id_template else ""
            if not vertex_id:
                return None
            if stubs is not None:
                stub = {name: render_text(value, scope) for name, value in edge.stub.items()}
                stubs.setdefault((end.record, vertex_id), {}).update({k: v for k, v in stub.items() if v})
            return end.record, vertex_id
        spec = self.definition.record(end.record)
        if not create:
            vertex_id = render_id(spec.id_template, scope)
            return (spec.name, vertex_id) if vertex_id else None
        vertex_id = self._vertex(spec, scope, vertices, aliases)
        return (spec.name, vertex_id) if vertex_id else None


def _reply_items(call: Call, reply: Any) -> list[Any]:
    """The items of one reply: the list at ``items``, or the reply (or the
    object at ``items``) as one item; ``set_fields`` added to each."""
    items = walk(reply, call.items) if call.items else reply
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return []
    if call.set_fields:
        items = [{**item, **call.set_fields} if isinstance(item, dict) else item for item in items]
    return items


def _collect(scope: Scope, source: str) -> list[str]:
    """Ids for a lookup: ``requester_id``, or ``comments[].author_id`` for
    every comment."""
    if "[]." in source:
        each, _, field = source.rpartition("[].")
        return [as_text(read(item, field)) for item in expand(scope, each + "[]") if read(item, field) not in (None, "")]
    value = read(scope, source)
    if isinstance(value, list):
        return [as_text(item) for item in value if item not in (None, "")]
    return [as_text(value)] if value not in (None, "") else []


def _typed(value: Any, attribute_type: str) -> Any:
    if value is None:
        return None
    if attribute_type in ("INT", "UINT"):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    if attribute_type in ("DOUBLE", "FLOAT"):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    if attribute_type == "BOOL":
        return value if isinstance(value, bool) else as_text(value).lower() == "true"
    return as_text(value)


def _clean(params: Any) -> dict[str, Any]:
    """Parameters to send: empty ones dropped, and a structured one (an
    object, or a list holding objects or lists) sent as JSON text, as APIs
    that take a JSON filter in the query string expect. A list of plain
    values is sent as the parameter repeated."""
    cleaned: dict[str, Any] = {}
    for key, value in (params or {}).items():
        if value in (None, ""):
            continue
        if isinstance(value, dict) or (
            isinstance(value, list) and any(isinstance(item, (dict, list)) for item in value)
        ):
            value = json.dumps(value, separators=(",", ":"))
        cleaned[key] = value
    return cleaned


def _unique_edges(edges: list[EdgeRecord]) -> list[EdgeRecord]:
    seen: set[tuple[str, str, str, str, str]] = set()
    unique: list[EdgeRecord] = []
    for edge in edges:
        key = (edge.source_type, edge.source_id, edge.edge_type, edge.target_type, edge.target_id)
        if key not in seen:
            seen.add(key)
            unique.append(edge)
    return unique


def _failed_bundle(definition: ConnectorDefinition, key: str, error: str) -> RecordBundle:
    return RecordBundle(
        key=key,
        root_type=definition.root.name,
        root_id="",
        vertices=[],
        edges=[],
        texts=[],
        complete=False,
        error=error,
    )
