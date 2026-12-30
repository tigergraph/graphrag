"""Bounded foreground admission with a reserved turn completion lane."""
from contextlib import contextmanager
from threading import BoundedSemaphore, Condition
from time import monotonic

from anyio import CapacityLimiter
from anyio.to_thread import run_sync

from .metrics import ADMISSION_REJECTED, QUEUE_WAIT


class HistoryAdmission:
    def __init__(self, limit):
        self.slots = BoundedSemaphore(limit)
        self.available = Condition()
        self.running = False
        self.completions_waiting = 0
        self.completion_workers = CapacityLimiter(1)

    @contextmanager
    def foreground(self):
        from .store import HistoryError
        if not self.slots.acquire(blocking=False):
            ADMISSION_REJECTED.labels("storage").inc()
            raise HistoryError("overloaded")
        try:
            yield
        finally:
            self.slots.release()

    @contextmanager
    def dispatch(self, lane, queued_at):
        completion = lane == "completion"
        with self.available:
            if completion:
                self.completions_waiting += 1
            try:
                self.available.wait_for(lambda: not self.running and (
                    completion or self.completions_waiting == 0))
                self.running = True
            finally:
                if completion:
                    self.completions_waiting -= 1
        try:
            yield lambda: QUEUE_WAIT.labels(lane).observe(monotonic() - queued_at)
        finally:
            with self.available:
                self.running = False
                self.available.notify_all()

    @contextmanager
    def idle(self):
        # Maintenance yields until foreground and completion dispatch are idle.
        with self.available:
            admitted = not self.running and not self.completions_waiting
            if admitted:
                self.running = True
        try:
            yield admitted
        finally:
            if admitted:
                with self.available:
                    self.running = False
                    self.available.notify_all()

    async def complete(self, function):
        return await run_sync(function, limiter=self.completion_workers)
