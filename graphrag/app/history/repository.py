"""Repository over the Phase 3A query contract and Phase 3B staged protocol."""

import json

from .db import GraphDB, StorageError
from .store import Coordinator, HistoryError, HistoryStore, row_order, uid


class TigerGraphHistoryRepository(HistoryStore):
    """Application repository for the shared staged implementation."""

    def __init__(self, transport, digest_key, *, timing=None, **options):
        super().__init__(GraphDB(transport), Coordinator(), digest_key, timing=timing, **options)

    def access(self):
        return self.coordinator.lock

    def start(self):
        return self.recover_pending(writer_fenced=True)

    def owned_room(self, principal_key, conversation_id, *, allow_deleted=False):
        uid(conversation_id)
        snap = self._snapshot(CH_User=[principal_key], CH_Conversation=[conversation_id])
        room = snap.row("CH_Conversation", conversation_id)
        if (room is None or room["owner_key"] != principal_key
                or room["lifecycle_state"] not in ({"ACTIVE", "DELETED"} if allow_deleted else {"ACTIVE"})
                or not snap.member("CH_Conversation", conversation_id, principal_key, "CH_OWNED_BY")):
            raise HistoryError("not_found")
        return room

    def receipt(self, scope, action, conversation_id, request_id):
        ident = self.operation_id(scope, action, conversation_id, request_id)
        row = self.db.snapshot({"CH_Operation": [ident]}).row("CH_Operation", ident)
        if row and row["operation_state"] != "COMMITTED":
            raise StorageError("Unresolved history receipt")
        return row

    def stored_message(self, conversation_id, message_id):
        uid(message_id)
        view = self._snapshot(CH_Conversation=[conversation_id], CH_Message=[message_id])
        return self._member(view, "CH_Message", message_id, conversation_id)

    def list_across_graphs(self, principal_key, graph_keys, boundary):
        result = self.db.query("ch_list_conversations", {
            "principal_key": principal_key, "graph_keys": graph_keys, "read_committed": True, **boundary,
        })
        result["conversations"].sort(key=lambda row: row_order(row, "Rows", "updated_ms", "conversation_id"),
                                     reverse=True)
        return result

    @staticmethod
    def result(receipt):
        return json.loads(receipt["result_json"]) if receipt else None
