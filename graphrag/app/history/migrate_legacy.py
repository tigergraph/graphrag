"""Offline operator command for reviewed, journaled legacy imports."""

import argparse
import base64
import hmac
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path

from .db import RELATIONS, StorageError
from .legacy_source import (
    TraceFiles,
    is_owner,
    json_object,
    milliseconds,
    project_room,
    reference,
    source_connection,
    source_file,
)
from .runtime import HistoryRuntime
from .store import (
    MAX_PLAN,
    HistoryError,
    canonical,
    clock_ms,
    fields_match,
    key,
    make_plan,
    sha,
    uid,
)

# A whole conversation is one publication. Use the stock verifier's bounded
# vertex set, including its room and owner endpoints.
MAX_IMPORT_CHILDREN = 158


def read_proof(path, account):
    if path.is_symlink() or not path.is_file():
        raise HistoryError("missing_owner_proof")
    try:
        with path.open("rb") as stream:
            header = stream.read(12001).decode("ascii").strip()
        scheme, _, value = header.partition(" ")
        if scheme.lower() == "basic":
            # Exclude the API's sentinel credential forms, which can mint
            # tokens. Offline review accepts a normal login or existing token.
            asserted, _, _ = (
                base64.b64decode(value, validate=True).decode().partition(":")
            )
            if asserted != account:
                raise ValueError("Unexpected credential identity")
        elif scheme.lower() != "bearer":
            raise ValueError("Unsupported credential scheme")
        return header
    except (OSError, UnicodeError, ValueError):
        raise HistoryError("invalid_owner_proof") from None


@dataclass(frozen=True)
class Draft:
    scope: object
    publication: dict
    children: dict
    edges: list
    request_id: str

    @property
    def cid(self):
        return self.publication["conversation_id"]

    @property
    def recipe(self):
        return sha(canonical([self.publication, self.children, self.edges]))

    def operation_id(self, repo):
        return repo.operation_id(self.scope, "IMPORT", self.cid, self.request_id)

    def digest(self, repo):
        return hmac.new(
            repo.digest_key, canonical([0, self.recipe]).encode(), "sha256"
        ).hexdigest()

    def plan(self, *, include_user):
        new = dict(self.children)
        if include_user:
            new["CH_User"] = {
                self.scope.principal_key: {"created_ms": self.publication["created_ms"]}
            }
        return make_plan(
            self.publication, {"status": "imported"}, new=new, edges=self.edges
        )

    def ids(self, repo):
        return repo._ids(self.plan(include_user=False))

    def import_into(self, repo):
        def build(snapshot, _, __, ___):
            return self.plan(
                include_user=snapshot.row("CH_User", self.scope.principal_key) is None
            )

        return repo._apply(
            "IMPORT", self.scope, self.request_id, self.cid, 0, self.recipe, build
        )


class Review:
    def __init__(self, runtime, sqlite, traces, manifest, credentials):
        self.runtime = runtime
        self.repo = runtime.service.repository
        self.sqlite = sqlite
        self.credentials = credentials
        self.manifest = json_object(manifest.read_bytes())
        if set(self.manifest) != {
            "snapshot_id",
            "captured_at",
            "owners",
            "conversations",
        }:
            raise HistoryError("invalid_mapping_manifest")
        self.snapshot = uid(self.manifest["snapshot_id"])
        self.capture_ms = milliseconds(self.manifest["captured_at"])
        if (
            not 0 < self.capture_ms <= clock_ms()
            or not isinstance(self.manifest["owners"], dict)
            or not isinstance(self.manifest["conversations"], dict)
        ):
            raise HistoryError("invalid_mapping_manifest")
        self.archive = TraceFiles(traces, self.reject)
        self.quarantine = []
        self.scopes = {}
        self.drafts = []
        self.already_committed = 0

    def reject(self, kind, ident, reason, row_id=None):
        row = {"kind": kind, "id": reference(ident), "reason": reason}
        if type(row_id) is int:
            row["source_row"] = row_id
        self.quarantine.append(row)

    def map_scope(self, cid, legacy_owner, *, verify_fresh=False):
        if not is_owner(legacy_owner):
            raise HistoryError("missing_or_unverified_owner")
        binding = self.manifest["conversations"].get(cid)
        if (
            not isinstance(binding, dict)
            or set(binding) != {"owner", "graph", "graph_key", "evidence"}
            or not (
                isinstance(binding["evidence"], str) and binding["evidence"].strip()
            )
        ):
            raise HistoryError("missing_graph_binding")
        if binding["owner"] != legacy_owner:
            raise HistoryError("source_owner_mismatch")
        owner = self.manifest["owners"].get(legacy_owner)
        if (
            not isinstance(owner, dict)
            or set(owner) != {"account", "principal_key", "evidence"}
            or not is_owner(owner["account"])
            or not isinstance(owner["evidence"], str)
            or not owner["evidence"].strip()
        ):
            raise HistoryError("missing_owner_binding")
        if not isinstance(binding["graph"], str):
            raise HistoryError("unverified_graph_binding")
        target_key, graph_key = uid(owner["principal_key"]), uid(binding["graph_key"])
        cache_key = (owner["account"], target_key, binding["graph"], graph_key)
        if not verify_fresh and cache_key in self.scopes:
            return self.scopes[cache_key]
        proof = self.credentials / (owner["account"] + ".auth")
        header = read_proof(proof, owner["account"])
        identity = self.runtime.identity
        try:
            account = identity.authenticate(header)
        except HistoryError:
            raise HistoryError("unverified_owner_binding") from None
        if account.username != owner["account"] or account.principal_key != target_key:
            raise HistoryError("unverified_owner_binding")
        try:
            principal = identity.authorize_graph(account, binding["graph"])
        except HistoryError:
            raise HistoryError("unverified_graph_binding") from None
        if principal.scope.graph_key != graph_key:
            raise HistoryError("unverified_graph_binding")
        self.scopes[cache_key] = principal.scope
        return principal.scope

    def source_plans(self):
        with closing(source_connection(self.sqlite)) as db:
            digest = source_file(self.sqlite)
            conflicts = {
                row[0]
                for row in db.execute(
                    "SELECT message_id FROM messages GROUP BY message_id HAVING COUNT(*) > 1"
                )
            }
            duplicate_rooms = {
                row[0]
                for row in db.execute(
                    "SELECT conversation_id FROM conversations GROUP BY conversation_id HAVING COUNT(*) > 1"
                )
            }
            conversations = db.execute(
                "SELECT * FROM conversations ORDER BY conversation_id, id"
            )
            messages = db.execute("SELECT * FROM messages ORDER BY conversation_id, id")
            groups = groupby(messages, lambda row: row["conversation_id"])
            current, children = next(groups, (None, None))

            # SQLite places NULL before text. Sort malformed non-text IDs predictably.
            def order(value):
                return (
                    (0, "")
                    if value is None
                    else (
                        (1, value)
                        if isinstance(value, (int, float))
                        else ((2, value) if isinstance(value, str) else (3, value))
                    )
                )

            def orphan(group):
                for row in group:
                    self.reject(
                        "message", row["message_id"], "missing_conversation", row["id"]
                    )

            for cid, rows in groupby(conversations, lambda row: row["conversation_id"]):
                for row in rows:
                    while children is not None and order(current) < order(cid):
                        orphan(children)
                        current, children = next(groups, (None, None))
                    messages_for_room = []
                    overflow = False
                    if children is not None and current == cid:
                        for child in children:
                            if len(messages_for_room) < MAX_IMPORT_CHILDREN:
                                messages_for_room.append(child)
                            else:
                                overflow = True
                        current, children = next(groups, (None, None))
                    try:
                        ident = uid(cid)
                        if cid in duplicate_rooms:
                            raise HistoryError("duplicate_conversation_id")
                        if overflow and row["deleted_at"] is None:
                            raise HistoryError("conversation_exceeds_staged_limit")
                        if any(
                            child["message_id"] in conflicts
                            for child in messages_for_room
                        ):
                            raise HistoryError("duplicate_message_id")
                        scope = self.map_scope(ident, row["user_id"])
                        publication, data, edges = project_room(
                            row,
                            messages_for_room,
                            scope,
                            self.snapshot,
                            self.capture_ms,
                            self.archive,
                        )
                        draft = Draft(
                            scope,
                            publication,
                            data,
                            edges,
                            key("legacy-import", self.snapshot, ident),
                        )
                        plan = draft.plan(include_user=True)
                        ids = draft.ids(self.repo)
                        if (
                            sum(map(len, ids.values())) > 160
                            or len(canonical({**plan, "before": None}).encode())
                            > MAX_PLAN - 4096
                        ):
                            raise HistoryError("conversation_exceeds_staged_limit")
                        self.drafts.append((draft, row["user_id"]))
                    except HistoryError as error:
                        if error.code == "trace_snapshot_changed":
                            raise
                        self.reject("conversation", cid, error.code, row["id"])
            while children is not None:
                orphan(children)
                current, children = next(groups, (None, None))
            self.archive.finish()
        if source_file(self.sqlite) != digest:
            raise HistoryError("sqlite_snapshot_changed")
        return digest

    def destination_review(self, pending):
        approved = []
        for draft, legacy_owner in self.drafts:
            op_id = draft.operation_id(self.repo)
            ids = draft.ids(self.repo)
            if sum(map(len, ids.values())) < 160:
                view = self.repo.db.snapshot({**ids, "CH_Operation": [op_id]})
                receipt = view.row("CH_Operation", op_id)
            else:
                view = self.repo.db.snapshot(ids)
                receipt = self.repo.db.snapshot({"CH_Operation": [op_id]}).row(
                    "CH_Operation", op_id
                )
            if receipt:
                if receipt["request_digest"] != draft.digest(self.repo) or (
                    receipt["operation_state"] != "COMMITTED" and op_id != pending
                ):
                    self.reject("conversation", draft.cid, "target_receipt_conflict")
                    continue
                if (
                    receipt["conversation_id"],
                    receipt["principal_key"],
                    receipt["graph_key"],
                    receipt["operation_kind"],
                ) != (
                    draft.cid,
                    draft.scope.principal_key,
                    draft.scope.graph_key,
                    "IMPORT",
                ):
                    raise StorageError("Malformed migration receipt")
                if receipt["operation_state"] == "COMMITTED":
                    self.already_committed += 1
            elif any(view.rows[k] for k in ids if k != "CH_User"):
                self.reject("conversation", draft.cid, "target_identifier_conflict")
                continue
            approved.append((draft, legacy_owner))
        return approved

    def seal(self, digest, approved):
        source = [
            self.snapshot,
            self.capture_ms,
            digest,
            self.manifest,
            sorted(self.archive.inventory),
        ]
        proposals = [[draft.cid, draft.recipe] for draft, _ in approved]
        quarantined = sorted(self.quarantine, key=canonical)
        target = str(self.runtime.transport.client.base_url)
        seal = hmac.new(
            self.repo.digest_key,
            canonical(
                ["legacy-import-v1", target, source, proposals, quarantined]
            ).encode(),
            "sha256",
        ).hexdigest()
        counts = Counter(conversations=0, tombstones=0, messages=0, traces=0, steps=0)
        for draft, _ in approved:
            counts["conversations"] += 1
            counts["tombstones"] += int(
                draft.publication["lifecycle_state"] == "DELETED"
            )
            counts["messages"] += len(draft.children.get("CH_Message", {}))
            counts["traces"] += len(draft.children.get("CH_Trace", {}))
            counts["steps"] += len(draft.children.get("CH_TraceStep", {}))
        return {
            "snapshot_id": self.snapshot,
            "approval_seal": seal,
            "counts": dict(counts),
            "quarantine": quarantined,
            "already_committed": self.already_committed,
        }


def reconcile(repo, draft):
    view = repo.db.snapshot(draft.ids(repo), links=True)
    cid, principal = draft.cid, draft.scope.principal_key
    if (
        not fields_match(view.row("CH_Conversation", cid), draft.publication)
        or not view.member("CH_Conversation", cid, principal, "CH_OWNED_BY")
        or not view.row("CH_User", principal)
    ):
        raise HistoryError("reconciliation_room")
    for kind in ("CH_Message", "CH_Trace", "CH_TraceStep"):
        expected = draft.children.get(kind, {})
        if set(expected) != set(view.rows[kind]) or any(
            not fields_match(view.row(kind, ident), row)
            for ident, row in expected.items()
        ):
            raise HistoryError("reconciliation_attributes")
    expected_edges = set()
    for edge, source, destination in draft.edges:
        expected_edges.add(f"{edge}|{source}|{destination}")
        expected_edges.add(f"{RELATIONS[edge][2]}|{destination}|{source}")
    if view.links != expected_edges:
        raise HistoryError("reconciliation_edges")
    for kind, reverse in (
        ("CH_Message", "CH_IN_CONVERSATION"),
        ("CH_Trace", "CH_TRACE_OF"),
    ):
        if any(not view.member(kind, ident, cid, reverse) for ident in view.rows[kind]):
            raise HistoryError("reconciliation_membership")
    receipt = repo.receipt(draft.scope, "IMPORT", cid, draft.request_id)
    if (
        not receipt
        or receipt["plan_json"]
        or receipt["request_digest"] != draft.digest(repo)
    ):
        raise HistoryError("reconciliation_receipt")
    if draft.publication["lifecycle_state"] == "ACTIVE":
        page = repo.messages(draft.scope, cid, page_size=100)
        actual = [v["v_id"] for v in page["messages"]]
        if page["has_more"]:
            previous = repo.messages(
                draft.scope, cid, page_size=100, before_id=page["next_before_id"]
            )
            if previous["status"] != "ok" or previous["has_more"]:
                raise HistoryError("reconciliation_order")
            actual = [v["v_id"] for v in previous["messages"]] + actual
        expected = sorted(
            draft.children.get("CH_Message", {}).values(),
            key=lambda row: row["sequence_no"],
        )
        if page["status"] != "ok" or actual != [row["message_id"] for row in expected]:
            raise HistoryError("reconciliation_order")


def execute(runtime, *, mode, sqlite, traces, manifest, credentials, reviewed=None):
    repo = runtime.service.repository
    with repo.access():
        pending = repo.db.pending()
        # Keep the durable fence dirty until we know no unresolved write remains.
        repo.coordinator.ready = not pending
        if pending and (mode != "apply" or len(pending) != 1):
            raise HistoryError("migration_pending_requires_reviewed_resume")
        review = Review(runtime, sqlite, traces, manifest, credentials)
        source_digest = review.source_plans()
        approved = review.destination_review(pending[0] if pending else None)
        report = review.seal(source_digest, approved)
        if mode == "dry-run":
            return report
        if reviewed is None or not hmac.compare_digest(
            str(reviewed.get("approval_seal", "")), report["approval_seal"]
        ):
            raise HistoryError("migration_review_required")
        if pending:
            op = repo._operation(pending[0])
            match = next(
                (pair for pair in approved if pair[0].operation_id(repo) == pending[0]),
                None,
            )
            if match is None or op["request_digest"] != match[0].digest(repo):
                raise HistoryError("migration_pending_scope_mismatch")
            draft, owner = match
            if review.map_scope(draft.cid, owner, verify_fresh=True) != draft.scope:
                raise HistoryError("migration_scope_changed")
            expected = draft.plan(include_user=False)
            staged = json_object(op["plan_json"])
            staged_user = staged["new"].pop("CH_User", None)
            expected_user = draft.plan(include_user=True)["new"]["CH_User"]
            if (
                staged.get("before") is not None
                or ("before" not in staged)
                or staged_user not in (None, expected_user)
                or any(
                    canonical(staged[field]) != canonical(expected[field])
                    for field in ("new", "updated", "edges", "publication")
                )
            ):
                raise HistoryError("migration_pending_plan_mismatch")
            repo.recover_pending(writer_fenced=True, allow_import=True)
        replayed, inserted = 0, 0
        for draft, owner in approved:
            if review.map_scope(draft.cid, owner, verify_fresh=True) != draft.scope:
                raise HistoryError("migration_scope_changed")
            if mode == "apply":
                result = draft.import_into(repo)
                if result.get("replayed"):
                    replayed += 1
                else:
                    inserted += 1
            reconcile(repo, draft)
        return {
            **report,
            "inserted": inserted,
            "replayed": replayed,
            "reconciled": len(approved),
        }


def main():
    from routers.ui import _parse_user_roles_detail

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("dry-run", "apply", "reconcile"))
    for name in ("sqlite", "traces", "manifest", "credentials", "reviewed", "report"):
        parser.add_argument(
            "--" + name, type=Path, required=name not in {"reviewed", "report"}
        )
    args = parser.parse_args()
    if args.mode != "dry-run" and args.reviewed is None:
        parser.error("--reviewed is required for apply and reconcile")
    runtime = None
    try:
        reviewed = json_object(args.reviewed.read_bytes()) if args.reviewed else None
        # Reserve a new report file before any target mutation.
        if args.report:
            output = args.report.open("x", encoding="utf-8")
        else:
            output = None
        try:
            runtime = HistoryRuntime.start(_parse_user_roles_detail, recover=False)
            if runtime.backend != "tigergraph":
                raise HistoryError("migration_requires_tigergraph_backend")
            result = execute(
                runtime,
                mode=args.mode,
                sqlite=args.sqlite,
                traces=args.traces,
                manifest=args.manifest,
                credentials=args.credentials,
                reviewed=reviewed,
            )
            rendered = json.dumps(result, indent=2) + "\n"
            (output or sys.stdout).write(rendered)
        finally:
            if output is not None:
                output.close()
    except HistoryError as error:
        print(f"Migration stopped ({error.code})", file=sys.stderr)
        return 2
    except (StorageError, OSError, ValueError, sqlite3.Error) as error:
        print(f"Migration stopped ({type(error).__name__})", file=sys.stderr)
        return 2
    finally:
        if runtime is not None:
            runtime.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
