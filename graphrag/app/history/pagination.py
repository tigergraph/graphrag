"""Legacy array responses with optional principal- and scope-bound keyset pages."""

import base64
import hashlib
import hmac
import json

from .db import StorageError
from .store import HistoryError, canonical

MAX_ARRAY_ROWS = 10000
MAX_ARRAY_BYTES = 24 * 1024 * 1024


def signature(key, scope, body):
    return hmac.new(key, canonical(["history-pagination-v1", scope]).encode() + body, hashlib.sha256).digest()


def encode_boundary(boundary, key, scope):
    body = canonical(boundary).encode()
    return base64.urlsafe_b64encode(signature(key, scope, body) + body).decode()


def decode_boundary(cursor, key, scope):
    try:
        if len(cursor) > 1024:
            raise ValueError("Cursor is too large")
        packed = base64.b64decode(cursor, altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(packed).decode("ascii") != cursor:
            raise ValueError("Noncanonical cursor encoding")
        mac, body = packed[:32], packed[32:]
        if not hmac.compare_digest(signature(key, scope, body), mac):
            raise ValueError("Cursor does not match this scope")
        value = json.loads(body)
        if not isinstance(value, dict):
            raise ValueError("Cursor is malformed")
        return value
    except (ValueError, UnicodeError):
        raise HistoryError("invalid_cursor") from None


def collect(read, *, key, scope, size=None, cursor=None, older_pages=False):
    if size is not None and (type(size) is not int or not 1 <= size <= 100):
        raise HistoryError("invalid_argument")
    if cursor is not None and size is None:
        raise HistoryError("invalid_cursor")
    boundary = decode_boundary(cursor, key, scope) if cursor is not None else {}
    if size is not None:
        page = read(dict(boundary, page_size=size))
        next_cursor = encode_boundary(page["next"], key, scope) if page["next"] else None
        return page["records"], next_cursor
    pages, seen, n, payload = [], set(), 0, 0
    while True:
        page = read(dict(boundary, page_size=100))
        rows, boundary = page["records"], page["next"]
        n += len(rows)
        payload += len(canonical(rows).encode())
        if n > MAX_ARRAY_ROWS or payload > MAX_ARRAY_BYTES:
            raise HistoryError("history_too_large")
        pages.append(rows)
        if not boundary:
            break
        marker = canonical(boundary)
        if marker in seen or not rows:
            raise StorageError("History pagination did not advance")
        seen.add(marker)
    return [row for page in (reversed(pages) if older_pages else pages) for row in page], None
