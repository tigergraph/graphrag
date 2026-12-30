"""Single-host writer admission with a durable clean-shutdown marker."""

import os
import stat
from pathlib import Path

from .store import HistoryError


class ProcessFence:
    def __init__(self, path):
        self.path = Path(path)
        self.stream = None

    def acquire(self, *, confirm_drained=False):
        if os.name != "posix":
            raise HistoryError("history_writer_requires_posix_flock")
        import fcntl

        flags = os.O_RDWR | os.O_NOFOLLOW
        fresh = False
        try:
            fd = os.open(self.path, flags | os.O_CREAT | os.O_EXCL, 0o600)
            fresh = True
        except FileExistsError:
            fd = os.open(self.path, flags)
        self.stream = os.fdopen(fd, "r+b", buffering=0)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise HistoryError("invalid_history_writer_fence")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise HistoryError("history_writer_already_active") from None
            if not fresh and self.stream.read(16) != b"CLEAN\n" and not confirm_drained:
                raise HistoryError("history_writer_drain_required")
            self._mark(b"DIRTY\n")
            if fresh:
                directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except BaseException:
            self.release(clean=False)
            raise

    def _mark(self, content):
        self.stream.seek(0)
        self.stream.write(content)
        self.stream.truncate()
        os.fsync(self.stream.fileno())

    def release(self, *, clean):
        if self.stream is not None:
            try:
                if clean:
                    self._mark(b"CLEAN\n")
            finally:
                self.stream.close()
                self.stream = None


def confirm_writer_drained(path):
    """Operator-only. Call after independently stopping and draining the former writer."""
    fence = ProcessFence(path)
    fence.acquire(confirm_drained=True)
    fence.release(clean=True)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Acknowledge a drained history writer")
    parser.add_argument("--confirm-drained", required=True, metavar="FENCE_FILE")
    args = parser.parse_args()
    confirm_writer_drained(args.confirm_drained)
