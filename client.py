"""A small client for the Postyard REST API, standard library only."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

from agent.secret_scope import get_secret
from hermes_cli.urllib_security import open_credentialed_url

VERSION = "0.1.0"
DEFAULT_BASE_URL = "https://api.postyard.dev"
KEY_NAME = "POSTYARD_API_KEY"
KEY_SHAPE = re.compile(r"py_live_[\x21-\x7e]+")
TIMEOUT_SECONDS = 30
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


class PostyardError(Exception):
    """An error the model can act on: the API's code and message, or the plugin's own."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.body = {"code": code, "message": message, **{k: v for k, v in extra.items() if v is not None}}


def checked_base_url(raw: Any) -> str:
    base = str(raw or DEFAULT_BASE_URL).strip().rstrip("/")
    parts = urllib.parse.urlsplit(base)
    plain_loopback = parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS
    if not parts.hostname or parts.username or not (parts.scheme == "https" or plain_loopback):
        raise PostyardError("invalid_base_url", "The plugin's base_url must be an https URL.")
    return base


def checked_id(field: str, raw: Any) -> str:
    """IDs go into URL paths, so anything that is not a UUID is refused before the request."""
    try:
        return str(uuid.UUID(str(raw)))
    except ValueError:
        raise PostyardError("invalid", f"{field} must be a UUID from an earlier Postyard result.") from None


class Client:
    def __init__(self, base_url: Any = None) -> None:
        self.base_url = checked_base_url(base_url)

    def request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = TIMEOUT_SECONDS,
    ) -> Any:
        key = (get_secret(KEY_NAME) or "").strip()
        if not key:
            raise PostyardError("not_configured", f"{KEY_NAME} is not set.")
        # Another service's key must not reach Postyard, and urllib repeats a key with a line break in its error.
        if not KEY_SHAPE.fullmatch(key):
            raise PostyardError("invalid_key", f"{KEY_NAME} is not a Postyard API key, which starts with py_live_ and has no spaces.")
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        request = urllib.request.Request(
            url,
            method=method,
            data=None if body is None else json.dumps(body).encode("utf-8"),
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": f"postyard-hermes/{VERSION}",
                **(headers or {}),
            },
        )
        try:
            with open_credentialed_url(request, timeout=timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as error:
            raise _api_error(error) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise PostyardError("unreachable", "Postyard could not be reached. Try again later.") from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise PostyardError("response_too_large", "The message is too large to read here. Open it in a mail app.")
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            raise PostyardError("bad_response", "Postyard returned an unexpected response.") from None


def _api_error(error: urllib.error.HTTPError) -> PostyardError:
    try:
        detail = json.loads(error.read(64 * 1024))["error"]
        code, message = str(detail["code"]), str(detail["message"])
        request_id = detail.get("request_id")
    except (ValueError, KeyError, TypeError, OSError):
        code, message, request_id = "http_error", f"Postyard answered HTTP {error.code}.", None
    return PostyardError(
        code, message, status=error.code, request_id=request_id, retry_after=error.headers.get("Retry-After")
    )
