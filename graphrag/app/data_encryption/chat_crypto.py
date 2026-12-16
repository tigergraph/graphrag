# Copyright (c) 2024-2026 TigerGraph, Inc.
#
# This program may be redistributed and/or modified under the terms of the GNU
# Affero General Public License as published by the Free Software Foundation,
# either version 3 of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU Affero General Public License for more
# details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""Encrypted chat history.

GraphRAG encrypts the message content and the feedback comment before it
sends a message to the chat-history service, and decrypts them when it reads
them back. The chat-history service stores only cipher text and has no key.
"""

from __future__ import annotations

import base64
import logging
from typing import Any, Callable, Optional

import httpx

from data_encryption.keys import (DataKeys, DecryptError, KeyFileError, decrypt_text,
                                  decrypt_unbound_text, encrypt_text, is_encrypted_text,
                                  is_unbound_text, text_blob, value_key_id)
from data_encryption.key_manager import CHAT_TARGET

logger = logging.getLogger(__name__)

FIELDS = ("content", "comment")

# Shown in place of a field that cannot be decrypted (its data key is gone,
# the value is damaged, or it was copied from another message), so one bad
# row does not fail a whole conversation or the feedback page.
UNREADABLE = "[This message cannot be decrypted.]"


def _aad(message_id, field: str) -> bytes:
    """What a chat value is bound to: its message and its field."""
    return f"graphrag-chat:{message_id}:{field}".encode()


def encrypt_message(manager, message: dict) -> dict:
    """A copy of ``message`` with its text fields encrypted. Raises Locked.

    Text from a client is always encrypted, also when it looks encrypted
    already: a client must not be able to store a value of its choosing."""
    keys = manager.keys(CHAT_TARGET)
    out = dict(message)
    for f in FIELDS:
        v = out.get(f)
        if isinstance(v, str) and v:
            out[f] = encrypt_text(keys, v, _aad(out.get("message_id"), f))
    return out


def decrypt_messages(manager, data: Any) -> Any:
    """``data`` (a message, a list of them, or a response that holds them)
    with the text fields decrypted in place. Raises Locked; a field that
    cannot be decrypted is replaced with ``UNREADABLE``."""
    keys: Optional[DataKeys] = None

    def walk(obj):
        nonlocal keys
        if isinstance(obj, list):
            for x in obj:
                walk(x)
        elif isinstance(obj, dict):
            for k, v in obj.items():
                if k in FIELDS and is_encrypted_text(v):
                    keys = keys or manager.keys(CHAT_TARGET)
                    try:
                        obj[k] = decrypt_text(keys, v, _aad(obj.get("message_id"), k))
                    except (DecryptError, KeyFileError) as exc:
                        logger.warning(f"encryption: chat message {obj.get('message_id')} "
                                       f"{k} cannot be decrypted: {exc}")
                        obj[k] = UNREADABLE
                elif isinstance(v, (list, dict)):
                    walk(v)
    walk(data)
    return data


# --------------------------------------------------------------------------
# Admin calls to the chat-history service
# --------------------------------------------------------------------------

def _service():
    from common.config import db_config, graphrag_config
    base = graphrag_config.get("chat_history_api")
    if not base:
        raise RuntimeError("chat_history_api is not configured")
    user, pwd = db_config.get("username", ""), db_config.get("password", "")
    auth = base64.b64encode(f"{user}:{pwd}".encode()).decode()
    return base.rstrip("/"), {"Authorization": f"Basic {auth}"}


def _pages(client, base, headers, page: int = 500):
    after = 0
    while True:
        res = client.get(f"{base}/messages", params={"after": after, "limit": page},
                         headers=headers)
        res.raise_for_status()
        rows = res.json() or []
        if not rows:
            return
        yield rows
        after = rows[-1]["id"]
        if len(rows) < page:
            return


def sweep_chat(target: str, keys: DataKeys, progress: Callable[[int], None]) -> int:
    """Encrypt every stored message with ``keys.active``."""
    base, headers = _service()
    done = 0
    with httpx.Client(timeout=60) as client:
        for rows in _pages(client, base, headers):
            updates = []
            for m in rows:
                change = {}
                for f in FIELDS:
                    v = m.get(f) or ""
                    if not v:
                        continue
                    aad = _aad(m.get("message_id"), f)
                    try:
                        if is_unbound_text(v):
                            v = decrypt_unbound_text(keys, v)
                        elif is_encrypted_text(v):
                            if value_key_id(text_blob(v)) == keys.active:
                                continue
                            v = decrypt_text(keys, v, aad)
                    except (DecryptError, KeyFileError) as exc:
                        # A value no key here can read (damaged, or its key is
                        # lost) stays as it is; it must not stop the sweep.
                        logger.warning(f"encryption: chat message {m.get('message_id')} {f} "
                                       f"cannot be decrypted and is left as it is: {exc}")
                        continue
                    change[f] = encrypt_text(keys, v, aad)
                if change:
                    updates.append({"message_id": m["message_id"], **{
                        f: change.get(f, m.get(f) or "") for f in FIELDS}})
            if updates:
                res = client.post(f"{base}/messages", json=updates, headers=headers)
                res.raise_for_status()
                done += len(updates)
                progress(done)
    return done


def has_encrypted_messages() -> bool:
    """Whether any stored message has an encrypted field."""
    base, headers = _service()
    with httpx.Client(timeout=60) as client:
        for rows in _pages(client, base, headers):
            if any(is_encrypted_text(m.get(f)) for m in rows for f in FIELDS):
                return True
    return False


def reset_chat(target: str) -> int:
    """Delete the messages that are encrypted (their key is lost)."""
    base, headers = _service()
    deleted = 0
    with httpx.Client(timeout=60) as client:
        ids = [m["message_id"] for rows in _pages(client, base, headers) for m in rows
               if any(is_encrypted_text(m.get(f)) for f in FIELDS)]
        for i in range(0, len(ids), 500):
            res = client.post(f"{base}/messages/delete", json={"message_ids": ids[i:i + 500]},
                              headers=headers)
            res.raise_for_status()
            deleted += len(ids[i:i + 500])
    logger.warning(f"encryption: deleted {deleted} chat messages whose key is lost")
    return deleted
