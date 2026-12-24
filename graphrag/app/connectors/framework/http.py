"""One REST client for every connector: auth, retries and error text."""

from __future__ import annotations

import base64
import logging
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Literal

import httpx

logger = logging.getLogger(__name__)

AuthKind = Literal["basic_email_token", "bearer", "api_key_header", "none"]
MAX_WAIT_SECONDS = 60.0


class ApiError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class ConnectorCallError(Exception):
    """An error the router shows to the user, with the HTTP status to send."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def call_error(exc: ApiError, label: str, messages: dict[int, str] | None = None) -> ConnectorCallError:
    """The user-facing error for a failed source call.

    ``messages`` (the definition's ``errors``) gives the text per status;
    401, 403 and 404 have a general default.
    """
    defaults = {
        401: f"{label} rejected the credentials.",
        403: f"{label} accepted the credentials but denied access.",
        404: f"{label} was not found at this address.",
    }
    text = (messages or {}).get(exc.status_code) or defaults.get(exc.status_code) or exc.message
    return ConnectorCallError(exc.status_code, text)


def auth_headers(kind: AuthKind, *, username: str = "", secret: str = "", header: str = "") -> dict[str, str]:
    if kind == "basic_email_token":
        token = base64.b64encode(f"{username}:{secret}".encode("utf-8")).decode("ascii")
        return {"Authorization": f"Basic {token}"}
    if kind == "bearer":
        return {"Authorization": f"Bearer {secret}"}
    if kind == "api_key_header":
        if not header:
            raise ValueError("api_key_header auth needs the header name")
        return {header: secret}
    return {}


def retry_after(response: httpx.Response, attempt: int) -> float:
    """Seconds to wait before retrying: the Retry-After header (seconds or an
    HTTP date), else exponential backoff; never more than a minute."""
    value = response.headers.get("Retry-After")
    if value:
        try:
            return min(max(float(value), 0.0), MAX_WAIT_SECONDS)
        except ValueError:
            try:
                when = parsedate_to_datetime(value)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                wait = (when - datetime.now(timezone.utc)).total_seconds()
                return min(max(wait, 0.0), MAX_WAIT_SECONDS)
            except (TypeError, ValueError):
                pass
    return float(min(2 ** attempt, 30))


def error_message(response: httpx.Response, label: str) -> str:
    """The error text of a failed reply, from the usual JSON error fields."""
    try:
        payload = response.json()
    except ValueError:
        return f"{label} returned HTTP {response.status_code}"
    if isinstance(payload, dict):
        for key in ("message", "description", "error_description", "error"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
            if isinstance(value, dict) and value.get("message"):
                return str(value["message"])
        messages = payload.get("errorMessages") or []
        if isinstance(messages, list) and messages:
            return "; ".join(str(item) for item in messages)
        errors = payload.get("errors")
        if isinstance(errors, dict) and errors:
            return "; ".join(f"{key}: {value}" for key, value in errors.items())
        if isinstance(errors, list) and errors:
            return "; ".join(
                str(item.get("title") or item.get("message") or item) if isinstance(item, dict) else str(item)
                for item in errors
            )
    return f"{label} returned HTTP {response.status_code}"


class RestClient:
    """JSON over HTTPS with retries on 429, 5xx and network errors."""

    def __init__(
        self,
        base_url: str,
        *,
        label: str,
        auth: AuthKind = "none",
        username: str = "",
        secret: str = "",
        header: str = "",
        timeout: float = 30.0,
        max_attempts: int = 4,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        headers: dict[str, str] | None = None,
    ):
        self.label = label
        self._max_attempts = max(1, max_attempts)
        self._sleep = sleep
        all_headers = {"Accept": "application/json"}
        all_headers.update(headers or {})
        all_headers.update(auth_headers(auth, username=username, secret=secret, header=header))
        self._client = httpx.Client(
            base_url=base_url,
            headers=all_headers,
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
        )

    def get(self, path: str, **params: Any) -> Any:
        return self.request("GET", path, params={k: v for k, v in params.items() if v is not None})

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        path = self._relative(path)
        last_error: Exception | None = None
        for attempt in range(self._max_attempts):
            try:
                response = self._client.request(method, path, **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt + 1 < self._max_attempts:
                    self._sleep(float(min(2 ** attempt, 30)))
                continue
            retryable = response.status_code == 429 or response.status_code >= 500
            if retryable and attempt + 1 < self._max_attempts:
                self._sleep(retry_after(response, attempt))
                continue
            if response.is_error:
                where = path.split("?", 1)[0]
                raise ApiError(response.status_code, f"{where}: {error_message(response, self.label)}")
            if response.status_code == 204 or not response.content:
                return None
            try:
                return response.json()
            except ValueError as exc:
                raise ApiError(response.status_code, f"{self.label} returned a reply that is not JSON") from exc
        raise ApiError(503, f"Unable to reach {self.label}: {last_error}") from last_error

    def _relative(self, path: str) -> str:
        """A link the source returned that already starts with the base
        URL's path (``/wiki/api/v2/...`` under ``https://x/wiki``) is taken
        from the host, not appended to the base path a second time."""
        base_path = self._client.base_url.path.rstrip("/")
        if base_path and path.startswith(base_path + "/"):
            return path[len(base_path):]
        return path

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "RestClient":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()
