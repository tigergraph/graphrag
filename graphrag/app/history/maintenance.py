"""Resumable, bounded maintenance on the same fenced coordinator as writes."""
from time import monotonic

from .db import StorageError
from .metrics import CLEANUP_BATCHES, CLEANUP_DURATION, CLEANUP_VERTICES, PENDING_OPERATIONS
from .store import step_key, uid


class HistoryMaintenance:
    def __init__(self, service, fence, *, grace_ms, batch_size):
        self.service = service
        self.fence = fence
        self.grace_ms = grace_ms
        self.batch_size = batch_size

    def batch(self, policy, *, principal_key=None):
        started = monotonic()
        outcome = "failure"
        if policy not in {"expired", "deleted"}:
            raise ValueError("Unknown history cleanup policy")
        principal_filter = uid(principal_key) if principal_key is not None else ""
        repo = self.service.repository
        try:
            with self.service.admission.idle() as admitted:
                if not admitted:
                    outcome = "busy"
                    return outcome
                with repo.access():
                    if self.fence.stream is None or self.service.closed or not repo.coordinator.ready:
                        outcome = "unavailable"
                        return outcome
                    try:
                        pending = repo.db.pending()
                        if pending:
                            PENDING_OPERATIONS.set(len(pending))
                            repo.coordinator.ready = False
                            outcome = "pending"
                            return outcome
                        params = dict(policy=policy, grace_ms=self.grace_ms,
                                      batch_size=self.batch_size, expected_ids=[], read_committed=True,
                                      principal_filter=principal_filter)
                        selected = repo.db.query("ch_retention", params)
                        status = selected.get("status")
                        if status == "pending":
                            PENDING_OPERATIONS.set(-1)
                            repo.coordinator.ready = False
                            outcome = "pending"
                            return outcome
                        if status in {"idle", "blocked"}:
                            outcome = status
                            return outcome
                        kind, ids = selected.get("kind"), selected.get("ids")
                        allowed = {"CH_TraceStep", "CH_Trace"}
                        if policy == "deleted":
                            allowed.add("CH_Message")
                        if (status != "selected" or kind not in allowed or not isinstance(ids, list)
                                or not 1 <= len(ids) <= self.batch_size):
                            raise StorageError("Unexpected cleanup selection")
                        for value in ids:
                            (step_key if kind == "CH_TraceStep" else uid)(value)
                        if len(set(ids)) != len(ids):
                            raise StorageError("Duplicate cleanup candidate")
                        result = repo.db.query("ch_retention", {
                            **params, "apply_batch": True, "expected_ids": ids,
                        })
                        if result.get("status") == "changed":
                            outcome = "changed"
                            return outcome
                        if (result.get("status") != "submitted" or result.get("kind") != kind
                                or sorted(result.get("ids", [])) != sorted(ids)):
                            raise StorageError("Unexpected cleanup result")
                        repo._wait(lambda: not repo.db.snapshot({kind: ids}).rows[kind], backoff=True)
                        CLEANUP_VERTICES.labels(kind).inc(len(ids))
                        outcome = "removed"
                        return outcome
                    except Exception:
                        # An unconfirmed delete has the same no-replacement-before-drain
                        # requirement as a lost publication response.
                        repo.coordinator.ready = False
                        PENDING_OPERATIONS.set(-1)
                        raise StorageError("History maintenance requires fenced reconciliation") from None
        finally:
            CLEANUP_BATCHES.labels(policy, outcome).inc()
            CLEANUP_DURATION.labels(policy).observe(monotonic() - started)
