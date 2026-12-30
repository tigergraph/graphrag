"""Trusted history service shared by the HTTP and WebSocket adapters."""

import asyncio
from dataclasses import dataclass
from time import monotonic

from starlette.concurrency import run_in_threadpool

from . import adapters, agent_access
from .admission import HistoryAdmission
from .metrics import ADMISSION_REJECTED
from .pagination import MAX_ARRAY_BYTES, MAX_ARRAY_ROWS, collect
from .store import HistoryError, MAX_CONTENT, Scope, canonical, clock_ms, key, text, uid


@dataclass(frozen=True)
class Turn:
    conversation_id: str
    trace_id: str
    question_id: str
    revision: int
    completion_id: str
    history: list
    scope: Scope
    replay: dict | None = None


class HistoryService:
    def __init__(self, repository, identity, *, admission_limit=4, active_turn_limit=4):
        self.repository = repository
        self.identity = identity
        self.admission = HistoryAdmission(admission_limit)
        self.active_turn_limit = active_turn_limit
        self.closed = False
        self.in_flight = set()

    def _guard(self, function, *, lane="foreground", queued_at=None):
        with (self.admission.dispatch(lane, monotonic() if queued_at is None else queued_at) as acquired,
              self.repository.access()):
            acquired()
            if self.closed:
                raise HistoryError("recovery_required")
            self.repository._ready()
            return function()

    async def _foreground(self, function, *args, **kwargs):
        queued_at = monotonic()
        async def admitted():
            # The worker owns the slot even if the HTTP caller disconnects.
            with self.admission.foreground():
                return await run_in_threadpool(function, *args, queued_at=queued_at, **kwargs)

        work = asyncio.create_task(admitted())
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            work.add_done_callback(lambda finished: None if finished.cancelled() else finished.exception())
            raise

    def _call(self, authorization, graph_name, operation, *args, lane="foreground", queued_at=None, **kwargs):
        def call():
            principal = self.identity.resolve(authorization, graph_name)
            return operation(principal, *args, **kwargs)
        return self._guard(call, lane=lane, queued_at=queued_at)

    async def authorize_chat(self, authorization, graph_name, conversation_id=None, *, first_request_id=None):
        def check(principal):
            if conversation_id is not None:
                self._room_in_scope(principal.scope, conversation_id)
                return conversation_id, principal.scope
            cid = self.repository.new_conversation_id(principal.scope, first_request_id)
            return cid, principal.scope
        return await self._foreground(self._call, authorization, graph_name, check)

    def _room_in_scope(self, scope, conversation_id):
        room = self.repository.owned_room(scope.principal_key, conversation_id)
        if room["graph_key"] != scope.graph_key or room["graph_name"] != scope.graph_name:
            raise HistoryError("not_found")
        return room

    def _room_principal(self, account, conversation_id, *, allow_deleted=False):
        room = self.repository.owned_room(account.principal_key, conversation_id, allow_deleted=allow_deleted)
        name = next((name for name, ident in account.graphs.items() if ident == room["graph_key"]), None)
        if name is None or name != room["graph_name"]:
            raise HistoryError("not_found")
        return self.identity.authorize_graph(account, name), room

    def _allowed_graphs(self, account):
        graphs = {}
        for name in account.graphs:
            try:
                graphs[name] = self.identity.authorize_graph(account, name).scope.graph_key
            except HistoryError as error:
                if error.code != "not_found":
                    raise
        return graphs

    async def login(self, authorization):
        def read():
            account = self.identity.authenticate(authorization)
            graphs = self._allowed_graphs(account)
            return {"graphs": sorted(graphs), "roles": account.global_roles, "username": account.username,
                    "graph_roles": {name: roles for name, roles in account.graph_roles.items() if name in graphs}}
        return await self._foreground(self._guard, read)

    async def user_history(self, authorization, username, *, size=None, cursor=None):
        def read():
            account = self.identity.authenticate(authorization)
            if account.username != username:
                raise HistoryError("not_found")
            graphs = sorted(self._allowed_graphs(account).values())
            return collect(lambda page: adapters.conversations(
                self.repository.list_across_graphs(account.principal_key, graphs, page), account.username,
            ), key=self.repository.digest_key, scope=["list", account.principal_key, graphs],
                size=size, cursor=cursor)
        return await self._foreground(self._guard, read)

    def _message_pages(self, principal, conversation_id, size=None, cursor=None):
        scope = principal.scope
        return collect(lambda page: adapters.messages(self.repository.messages(scope, conversation_id, **page)),
                       key=self.repository.digest_key,
                       scope=["messages", scope.principal_key, scope.graph_key, conversation_id],
                       size=size, cursor=cursor, older_pages=True)

    async def conversation_history(self, authorization, conversation_id, *, size=None, cursor=None):
        def read():
            account = self.identity.authenticate(authorization)
            principal, _ = self._room_principal(account, conversation_id)
            return self._message_pages(principal, conversation_id, size, cursor)
        return await self._foreground(self._guard, read)

    async def feedback_report(self, authorization):
        def read():
            account = self.identity.authenticate(authorization)
            graphs = sorted(self._allowed_graphs(account).values())
            rooms, _ = collect(lambda page: adapters.conversations(
                self.repository.list_across_graphs(account.principal_key, graphs, page), account.username,
            ), key=self.repository.digest_key, scope=["list", account.principal_key, graphs])
            output, payload = [], 0
            for room in rooms:
                ident = room["conversation_id"]
                principal, _ = self._room_principal(account, ident)
                messages, _ = self._message_pages(principal, ident)
                payload += len(canonical(messages).encode())
                if len(output) + len(messages) > MAX_ARRAY_ROWS or payload > MAX_ARRAY_BYTES:
                    raise HistoryError("history_too_large")
                output.extend(messages)
            return output
        return await self._foreground(self._guard, read)

    async def change_feedback(self, authorization, request_id, conversation_id, message_id, vote, comment):
        def write():
            principal, room = self._room_principal(self.identity.authenticate(authorization), conversation_id)
            scope = principal.scope
            receipt = self.repository.receipt(scope, "FEEDBACK", conversation_id, request_id)
            revision = receipt["expected_revision"] if receipt else room["revision_no"]
            return self.repository.update_feedback(scope, request_id, conversation_id, revision,
                                                   message_id, vote, comment)
        return await self._foreground(self._guard, write)

    async def delete_chat(self, authorization, request_id, conversation_id):
        def write():
            principal, room = self._room_principal(self.identity.authenticate(authorization), conversation_id,
                                                    allow_deleted=True)
            scope = principal.scope
            receipt = self.repository.receipt(scope, "DELETE", conversation_id, request_id)
            revision = receipt["expected_revision"] if receipt else room["revision_no"]
            return self.repository.soft_delete(scope, request_id, conversation_id, revision)
        return await self._foreground(self._guard, write)

    def _cancel_orphan(self, scope, room):
        trace_id = room["active_trace_id"]
        if trace_id in self.in_flight:
            raise HistoryError("turn_in_progress")
        trace = self.repository.db.snapshot({"CH_Trace": [trace_id]}).row("CH_Trace", trace_id)
        if trace is None or trace["conversation_id"] != room["conversation_id"]:
            raise HistoryError("not_found")
        return self.repository.finish_turn(scope, key(trace_id, "orphan-cancel"), room["conversation_id"],
                                           room["revision_no"], trace_id, outcome="CANCELLED",
                                           error_code="interrupted",
                                           duration_s=min(86400, max(0, clock_ms() - trace["started_ms"]) / 1000))

    async def open_chat_turn(self, authorization, graph_name, request_id, conversation_id, question, *,
                             engine, model, socket_scope=None):
        def begin(principal):
            scope, repo = principal.scope, self.repository
            if socket_scope is not None and scope != socket_scope:
                raise HistoryError("not_found")
            room = self._room_in_scope(scope, conversation_id) if conversation_id else None
            # Reject malformed turns before any orphan reconciliation.
            text(question, MAX_CONTENT, required=True)
            text(model, 256)
            text(engine, 64, required=True)
            requested_room = conversation_id
            receipt = repo.receipt(scope, "BEGIN", requested_room, request_id)
            if receipt is None and room is not None:
                initial = repo.receipt(scope, "BEGIN", None, request_id)
                if initial and initial["conversation_id"] == conversation_id:
                    requested_room, receipt = None, initial
            if not receipt and len(self.in_flight) >= self.active_turn_limit:
                ADMISSION_REJECTED.labels("active_turns").inc()
                raise HistoryError("overloaded")
            parent, history = "", []
            if receipt:
                previous = repo.result(receipt)
                room = self._room_in_scope(scope, previous["conversation_id"])
                parent = repo.stored_message(room["conversation_id"], previous["question_id"])["parent_id"]
                revision = receipt["expected_revision"]
            elif room:
                if room["active_trace_id"]:
                    self._cancel_orphan(scope, room)
                    room = self._room_in_scope(scope, conversation_id)
                if room["tail_message_id"]:
                    tail = repo.stored_message(conversation_id, room["tail_message_id"])
                    parent = room["tail_message_id"] if tail["role_name"] == "system" else tail["parent_id"]
                revision = room["revision_no"]
                history = adapters.context(repo.context(scope, conversation_id))
            else:
                revision = 0
            result = repo.begin_turn(scope, request_id, revision, question, conversation_id=requested_room,
                                      new=requested_room is None, parent_id=parent, model=model, engine=engine)
            cid, tid = result["conversation_id"], result["trace_id"]
            completion_id = key(result["operation_id"], "chat-completion")
            fields = [cid, tid, result["question_id"], result["revision"], completion_id, history, scope]
            if receipt:
                completed = repo.result(repo.receipt(scope, "FINISH", cid, completion_id))
                if completed and completed["answer_id"]:
                    answer = repo.stored_message(cid, completed["answer_id"])
                    return Turn(*fields, replay=adapters.message(answer))
                if room["active_trace_id"] == tid and tid not in self.in_flight:
                    self._cancel_orphan(scope, room)
                raise HistoryError("turn_in_progress" if tid in self.in_flight else "turn_interrupted")
            self.in_flight.add(tid)
            return Turn(*fields)
        return await self._foreground(self._call, authorization, graph_name, begin)

    async def close_chat_turn(self, authorization, graph_name, turn, **outcome):
        queued_at = monotonic()

        def finish():
            try:
                return self._call(authorization, graph_name,
                                  lambda principal: self.repository.finish_turn(
                                      principal.scope, turn.completion_id, turn.conversation_id,
                                      turn.revision, turn.trace_id, **outcome),
                                  lane="completion", queued_at=queued_at)
            finally:
                with self.repository.access():
                    self.in_flight.discard(turn.trace_id)

        return await self.admission.complete(finish)

    def agent_history(self, authorization, turn, conversation_id=None):
        """Synchronous, read-only capability for the agent worker thread."""
        def read(principal):
            scope, repo = principal.scope, self.repository
            if scope != turn.scope or turn.trace_id not in self.in_flight:
                raise HistoryError("not_found")
            active = self._room_in_scope(scope, turn.conversation_id)
            if active["active_trace_id"] != turn.trace_id:
                raise HistoryError("not_found")
            if conversation_id is not None:
                self._room_in_scope(scope, conversation_id)
                pairs = adapters.context(repo.context(scope, conversation_id))
                messages = []
                for pair in reversed(pairs[-4:]):
                    if not agent_access.eligible_answer(pair["response"]):
                        continue
                    rows = [{"role": role, "text": agent_access.clip(pair[field], 600)}
                            for role, field in (("user", "query"), ("assistant", "response"))]
                    if agent_access.size(rows + messages) > 5600:
                        break
                    messages[:0] = rows
                return {"recent_messages": messages}
            page = adapters.conversations(repo.list_conversations(scope, page_size=5), principal.username)
            recent = []
            for row in page["records"]:
                cid = row["conversation_id"]
                pairs = adapters.context(repo.context(scope, cid))
                preview = next((pair["query"] for pair in reversed(pairs)
                                if agent_access.eligible_answer(pair["response"])), None)
                if preview is not None:
                    recent.append({"conversation_id": cid, "updated": row["update_ts"],
                                   "preview": agent_access.clip(preview, 120)})
                if len(recent) == 4:
                    break
            return {"recent_conversations": recent}
        with self.admission.foreground():
            return self._call(authorization, turn.scope.graph_name, read)

    async def list_conversations(self, authorization, graph_name, **page):
        def read(principal):
            return adapters.conversations(self.repository.list_conversations(principal.scope, **page),
                                          principal.username)
        return await self._foreground(self._call, authorization, graph_name, read)

    async def messages(self, authorization, graph_name, conversation_id, **page):
        def read(principal):
            return adapters.messages(self.repository.messages(principal.scope, conversation_id, **page))
        return await self._foreground(self._call, authorization, graph_name, read)

    async def context(self, authorization, graph_name, conversation_id, **options):
        def read(principal):
            return adapters.context(self.repository.context(principal.scope, conversation_id, **options))
        return await self._foreground(self._call, authorization, graph_name, read)

    async def trace(self, authorization, graph_name, answer_message_id):
        def read(principal):
            if not principal.trace_allowed:
                raise HistoryError("forbidden")
            result = self.repository.trace(principal.scope, answer_message_id, trace_allowed=True)
            return adapters.trace(result, principal.username)
        return await self._foreground(self._call, authorization, graph_name, read)

    async def trace_for_message(self, authorization, message_id):
        def read():
            account = self.identity.authenticate(authorization)
            if not account.trace_allowed:
                raise HistoryError("forbidden")
            uid(message_id)
            view = self.repository.db.snapshot({"CH_Message": [message_id]})
            row = view.row("CH_Message", message_id)
            if row is None or row["role_name"] not in {"user", "system"}:
                raise HistoryError("not_found")
            principal, _ = self._room_principal(account, row["conversation_id"])
            result = self.repository.trace(principal.scope, message_id, trace_allowed=True,
                                           by_question=row["role_name"] == "user")
            return adapters.trace(result, principal.username, protected=True)
        return await self._foreground(self._guard, read)

    async def _mutate(self, authorization, graph_name, method, *args, **kwargs):
        def write(principal):
            return method(principal.scope, *args, **kwargs)
        return await self._foreground(self._call, authorization, graph_name, write)

    async def begin_turn(self, authorization, graph_name, request_id, expected_revision, question, **options):
        return await self._mutate(authorization, graph_name, self.repository.begin_turn,
                                  request_id, expected_revision, question, **options)

    async def finish_turn(self, authorization, graph_name, request_id, conversation_id,
                          expected_revision, trace_id, **outcome):
        return await self._mutate(authorization, graph_name, self.repository.finish_turn,
                                  request_id, conversation_id, expected_revision, trace_id, **outcome)

    async def update_feedback(self, authorization, graph_name, request_id, conversation_id,
                              expected_revision, message_id, vote, comment=""):
        return await self._mutate(authorization, graph_name, self.repository.update_feedback,
                                  request_id, conversation_id, expected_revision, message_id, vote, comment)

    async def soft_delete(self, authorization, graph_name, request_id, conversation_id, expected_revision):
        return await self._mutate(authorization, graph_name, self.repository.soft_delete,
                                  request_id, conversation_id, expected_revision)
