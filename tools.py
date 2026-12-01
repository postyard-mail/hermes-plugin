"""Tool handlers. Each returns a JSON string and never raises."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Callable

from .client import Client, PostyardError, checked_id

logger = logging.getLogger(__name__)

MAX_TEXT_CHARS = 50_000
# Hermes stops a hook after 30 seconds, and then blocks every tool for a while.
APPROVAL_TIMEOUT_SECONDS = 10
MESSAGE_FIELDS = (
    "id", "conversation_id", "mailbox_id", "direction", "folder", "from", "from_name", "to", "cc", "reply_to",
    "subject", "preview", "received_at", "is_read", "is_handled", "has_attachments", "drafted_by",
)
SEND_OFF = (
    "Sending is off in this plugin. The draft is in the mailbox's Drafts folder: a person can review and send it "
    "from their mail app."
)


def _pick(record: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {k: record[k] for k in fields if record.get(k) not in (None, [], "")}


def _addresses(args: dict, name: str) -> list[str]:
    value = args.get(name) or []
    return [str(v) for v in (value if isinstance(value, list) else [value])]


def _shown(value: Any, limit: int = 200) -> str:
    """One line of printable characters: a sender's text must not restyle or extend an approval prompt."""
    line = " ".join("".join(c if c.isprintable() else " " for c in str(value)).split())
    return line if len(line) <= limit else line[:limit] + "…"


def _cut(text: Any) -> tuple[str | None, bool]:
    if not text:
        return None, False
    return text[:MAX_TEXT_CHARS], len(text) > MAX_TEXT_CHARS


class Tools:
    """The handlers, over a setting reader (`ctx.get_config`) so a changed setting applies at once."""

    def __init__(self, get_config: Callable[..., Any]) -> None:
        self._get_config = get_config

    def send_enabled(self) -> bool:
        return self._get_config("enable_send", default=False) is True

    def _client(self) -> Client:
        return Client(self._get_config("base_url", default=None))

    def handler(self, method: Callable[[Client, dict], Any]) -> Callable[..., str]:
        def run(args: dict, **kwargs: Any) -> str:
            try:
                return json.dumps(method(self._client(), args or {}), ensure_ascii=False)
            except PostyardError as error:
                return json.dumps({"error": error.body}, ensure_ascii=False)
            except Exception as error:
                # The type only: an error's text or traceback can hold the request's headers.
                logger.error("postyard tool failed: %s", type(error).__name__)
                return json.dumps({"error": {"code": "internal", "message": "The Postyard plugin failed."}})

        return run

    def status(self, client: Client, args: dict) -> dict:
        me = client.request("GET", "/v1/me")
        scopes = me.get("scopes") or []
        key_can_send = "mail.send" in scopes
        return {
            "scopes": scopes,
            "restriction": me.get("restriction"),
            "key_can_send": key_can_send,
            "send_tool_enabled": self.send_enabled(),
            "note": (
                "This API key can send mail. For draft-only access, replace it with a key that has the read_draft preset."
                if key_can_send
                else "This API key cannot send mail: Postyard's server refuses it."
            ),
        }

    def list_mailboxes(self, client: Client, args: dict) -> dict:
        data = client.request("GET", "/v1/mailboxes")["data"]
        fields = ("id", "address", "display_name", "aliases", "status", "unread_count")
        return {"mailboxes": [_pick(m, fields) for m in data]}

    def list_conversations(self, client: Client, args: dict) -> dict:
        query: dict[str, Any] = {"limit": max(1, min(int(args.get("limit") or 25), 100))}
        if args.get("mailbox_id"):
            query["mailbox_id"] = checked_id("mailbox_id", args["mailbox_id"])
        if args.get("query"):
            query["q"] = str(args["query"])
        for name in ("folder", "since", "cursor"):
            if args.get(name):
                query[name] = str(args[name])
        for name in ("unread_only", "include_handled"):
            if args.get(name) is not None:
                query[name] = "true" if args[name] else "false"
        return client.request("GET", "/v1/conversations", query=query)

    def get_conversation(self, client: Client, args: dict) -> dict:
        conversation_id = checked_id("conversation_id", args.get("conversation_id"))
        page = client.request("GET", f"/v1/conversations/{conversation_id}")
        return {
            "conversation": page["conversation"],
            "messages": [_pick(m, MESSAGE_FIELDS) for m in page["messages"]],
        }

    def get_message(self, client: Client, args: dict) -> dict:
        message_id = checked_id("message_id", args.get("message_id"))
        detail = client.request("GET", f"/v1/messages/{message_id}")
        text, text_cut = _cut(detail.get("text"))
        use_html = text is None or detail.get("text_is_preview") is True
        html, html_cut = _cut(detail.get("html")) if use_html else (None, False)
        return {
            "message": _pick(detail["message"], MESSAGE_FIELDS),
            **({"html": html} if html else {"text": text or ""}),
            "truncated": html_cut if html else text_cut,
            "attachments": [_pick(a, ("name", "content_type", "size")) for a in detail.get("attachments") or []],
        }

    def create_draft(self, client: Client, args: dict) -> dict:
        mailbox_id = checked_id("mailbox_id", args.get("mailbox_id"))
        body = {
            "to": _addresses(args, "to"),
            "cc": _addresses(args, "cc"),
            "bcc": _addresses(args, "bcc"),
            "subject": str(args.get("subject") or ""),
            "text": str(args.get("text") or ""),
        }
        return _drafted(client.request("POST", f"/v1/mailboxes/{mailbox_id}/drafts", body=body))

    def create_reply_draft(self, client: Client, args: dict) -> dict:
        message_id = checked_id("message_id", args.get("message_id"))
        body = {"text": str(args.get("text") or ""), "reply_all": args.get("reply_all") is True}
        return _drafted(client.request("POST", f"/v1/messages/{message_id}/reply-drafts", body=body))

    def mark_handled(self, client: Client, args: dict) -> dict:
        message_id = checked_id("message_id", args.get("message_id"))
        handled = args.get("handled") is not False
        client.request("POST", f"/v1/messages/{message_id}/handled", body={"handled": handled})
        return {"handled": handled}

    def approval(self, args: dict) -> tuple[str, str]:
        """The question to ask before a send, and a key for this draft with these recipients and this subject."""
        if not self.send_enabled():
            raise PostyardError("send_disabled", SEND_OFF)
        draft_id = checked_id("draft_id", args.get("draft_id"))
        path = f"/v1/messages/{draft_id}"
        draft = self._client().request("GET", path, timeout=APPROVAL_TIMEOUT_SECONDS)["message"]
        if draft["direction"] != "draft":
            raise PostyardError("invalid", "draft_id is not a draft.")
        to, cc, bcc = (", ".join(_shown(a, 320) for a in draft[name]) for name in ("to", "cc", "bcc"))
        if not (to or cc or bcc):
            raise PostyardError("invalid", "The draft has no recipient to ask about.")
        subject = json.dumps(_shown(draft["subject"]), ensure_ascii=False)
        content = f"To: {to or 'nobody'}. Cc: {cc or 'nobody'}. Bcc: {bcc or 'nobody'}. Subject: {subject}."
        return f"Send this Postyard draft at once? {content}", f"{draft_id}:{hashlib.sha256(content.encode()).hexdigest()[:16]}"

    def send_draft(self, client: Client, args: dict) -> dict:
        if not self.send_enabled():
            raise PostyardError("send_disabled", SEND_OFF)
        draft_id = checked_id("draft_id", args.get("draft_id"))
        key = args.get("idempotency_key")
        headers = {"Idempotency-Key": str(key)} if key else None
        return client.request("POST", f"/v1/drafts/{draft_id}/send", headers=headers)


def _drafted(message: dict) -> dict:
    return {
        "draft": _pick(message, MESSAGE_FIELDS),
        "sent": False,
        "note": "Saved in the mailbox's Drafts folder. Nothing was sent.",
    }
