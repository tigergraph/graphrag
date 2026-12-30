"""Low-cardinality metrics on the existing Prometheus registry."""
from prometheus_client import Counter, Gauge, Histogram

QUEUE_WAIT = Histogram("graphrag_history_queue_wait_seconds", "Time waiting for the history coordinator",
                       ["lane"], buckets=(.001,.01,.05,.1,.25,.5,1,2,5,10,20,40,80))
ADMISSION_REJECTED = Counter("graphrag_history_admission_rejections_total",
                             "History requests rejected before mutation", ["resource"])
RECOVERY_FAILURES = Counter("graphrag_history_recovery_failures_total", "Failed fenced startup recoveries")
PENDING_OPERATIONS = Gauge("graphrag_history_pending_operations",
                          "Known pending history operations. -1 means unknown and 2 means at least two.")
CLEANUP_BATCHES = Counter("graphrag_history_cleanup_batches_total", "History cleanup batch outcomes",
                         ["kind", "outcome"])
CLEANUP_VERTICES = Counter("graphrag_history_cleanup_vertices_total", "Independently verified removed vertices",
                           ["kind"])
CLEANUP_DURATION = Histogram("graphrag_history_cleanup_seconds", "History cleanup batch duration", ["kind"])
