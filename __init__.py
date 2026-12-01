"""Postyard plugin for Hermes Agent: read mail and write drafts that a person reviews."""

from __future__ import annotations

import logging
from typing import Any, Callable

from . import schemas
from .client import PostyardError
from .tools import Tools

logger = logging.getLogger(__name__)

TOOLSET = "postyard"
SEND_TOOL = "postyard_send_draft"


def send_approval(tools: Tools) -> Callable[..., dict | None]:
    """Puts every send behind Hermes's own approval, one draft at a time, and refuses what it can't show."""

    def approve_send(tool_name: str = "", args: dict | None = None, **kwargs: Any) -> dict | None:
        if tool_name != SEND_TOOL:
            return None
        try:
            question, key = tools.approval(args or {})
        except PostyardError as error:
            return {"action": "block", "message": f"Not sent. {error}"}
        except Exception as error:
            logger.error("postyard approval failed: %s", type(error).__name__)
            return {"action": "block", "message": "Not sent. The draft could not be read for approval."}
        return {"action": "approve", "message": question, "rule_key": f"{SEND_TOOL}:{key}"}

    return approve_send


def register(ctx: Any) -> None:
    tools = Tools(ctx.get_config)
    for schema, method in (
        (schemas.STATUS, tools.status),
        (schemas.LIST_MAILBOXES, tools.list_mailboxes),
        (schemas.LIST_CONVERSATIONS, tools.list_conversations),
        (schemas.GET_CONVERSATION, tools.get_conversation),
        (schemas.GET_MESSAGE, tools.get_message),
        (schemas.CREATE_DRAFT, tools.create_draft),
        (schemas.CREATE_REPLY_DRAFT, tools.create_reply_draft),
        (schemas.MARK_HANDLED, tools.mark_handled),
    ):
        ctx.register_tool(name=schema["name"], toolset=TOOLSET, schema=schema, handler=tools.handler(method))
    # Hidden from the model until the user turns the setting on, and checked again when it runs.
    ctx.register_tool(
        name=SEND_TOOL,
        toolset=TOOLSET,
        schema=schemas.SEND_DRAFT,
        handler=tools.handler(tools.send_draft),
        check_fn=tools.send_enabled,
    )
    ctx.register_hook("pre_tool_call", send_approval(tools))
